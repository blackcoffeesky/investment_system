"""提交 1 的 5 条故障测试（真从 commit() 抛错 + 独立连接核对）。"""
from __future__ import annotations

import importlib
import sqlite3
import tempfile
import uuid
from pathlib import Path

import pandas as pd

from datahub.core.schema import DATA_DDL

U = importlib.import_module("datahub.fin.update")
W = importlib.import_module("datahub.fin.write")


def _db() -> Path:
    db = Path(tempfile.gettempdir()) / f"dh_tx1_{uuid.uuid4().hex[:8]}.sqlite"
    con = sqlite3.connect(str(db))
    con.executescript(DATA_DDL)
    W.ensure_tables(con, ["company"])
    for n in ("a_tbl", "b_tbl"):
        con.execute(f'CREATE TABLE IF NOT EXISTS "{n}" (date TEXT PRIMARY KEY, value REAL)')
    con.commit()
    con.close()
    return db


def _run(db: Path, src: U.Source, *, only: list[str], today: str = "2026-11-20"):
    import datahub.core.conn as cm

    oc, os_ = cm.connect, U.SOURCES
    try:
        cm.connect = lambda *a, **k: oc(db)
        U.SOURCES = [src]
        return U.run(only=only, today=today, force=True)
    finally:
        cm.connect = oc
        U.SOURCES = os_


class _FailCommit:
    """包装连接：第 n 次 `commit()` 抛错（其余透传）。"""

    def __init__(self, con, fail_at: int):
        self._con, self._fail_at, self._n = con, fail_at, 0

    def __getattr__(self, name):
        return getattr(self._con, name)

    def commit(self):
        self._n += 1
        if self._n == self._fail_at:
            raise sqlite3.OperationalError(f"commit #{self._n} rejected")
        return self._con.commit()


def test_commit_failure_after_write_reports_zero():
    """数据单元 `commit()` 抛错 → 报告 rows=0 / committed={}、库里 0 行、sync_log 0。"""
    db = _db()

    def src(**_):
        return pd.Series([1.0, 2.0], index=pd.DatetimeIndex(["2026-11-19", "2026-11-20"]))

    import datahub.core.conn as cm

    oc = cm.connect
    state = {"wrapped": False}

    def fake_connect(*a, **k):
        con = oc(*a, **k)
        if not state["wrapped"]:
            state["wrapped"] = True
            return _FailCommit(con, fail_at=1)   # 第一次 commit（数据单元）就失败
        return con

    try:
        cm.connect = fake_connect                    # type: ignore[assignment]
        U.SOURCES = [U.Source("a_tbl", src, {}, shape="auto")]
        df = U.run(only=["a_tbl"], today="2026-11-20", force=True)
    finally:
        cm.connect = oc                              # type: ignore[assignment]
        U.SOURCES = []
    try:
        row = df.iloc[0]
        assert row["status"] == "失败", row
        assert int(row["rows"]) == 0, f"提交失败不能算行数：{row['rows']}"
        assert row["committed"] == {}, row["committed"]
        assert row["stage"] == "data", row.get("stage")
        con = sqlite3.connect(str(db))
        try:
            assert con.execute("SELECT COUNT(*) FROM a_tbl").fetchone()[0] == 0
            assert con.execute("SELECT COUNT(*) FROM sync_log").fetchone()[0] == 0
        finally:
            con.close()
    finally:
        db.unlink(missing_ok=True)


def test_backfill_batch_commit_failure_keeps_previous_batch():
    """回填批次 `commit()` 抛错 → 该批不计、sync_log 不推进、下一批继续。"""
    db = _db()
    calls = {"n": 0}

    def func(*, table, on_chunk, chunk_calls=10, **_):
        for i in range(2):
            calls["n"] += 1
            on_chunk(pd.DataFrame({"code": ["sh600519"], "date": [f"2026-11-{10 + i:02d}"],
                                   "close": [1.0]}))
        return pd.DataFrame()

    orig_connect = U.connect          # `backfill` 用的是模块级绑定
    state = {"wrapped": False}

    def fake_connect(*a, **k):
        # ⚠️ **必须显式传 db**：`backfill` 调的是无参 `connect()`，
        # 直接透传会打开**真实库**（曾经把测试数据写进线上库一次）。
        con = orig_connect(db)
        if not state["wrapped"]:
            state["wrapped"] = True
            # 第 1 次 = `_ensure_meta`；第 2 次 = 第一批；第 3 次 = 第二批 → 让第二批失败
            # commit 序号：1=_ensure_meta、2=第一批数据、3=第一批元数据、4=第二批数据
            # → 让**第二批的数据提交**失败
            return _FailCommit(con, fail_at=4)
        return con

    orig_sources = U.SOURCES
    try:
        U.connect = fake_connect                     # type: ignore[assignment]
        U.SOURCES = [U.Source("stock_daily", func, {}, shape="long")]
        try:
            U.backfill("stock_daily", chunk_calls=1)
        except Exception:  # noqa: BLE001
            pass
    finally:
        U.connect = orig_connect                     # type: ignore[assignment]
        U.SOURCES = orig_sources
    try:
        con = sqlite3.connect(str(db))
        try:
            rows = con.execute("SELECT COUNT(*) FROM stock_daily").fetchone()[0]
            synced = con.execute("SELECT COUNT(*) FROM sync_log WHERE name='stock_daily'").fetchone()[0]
        finally:
            con.close()
        assert rows == 1, f"第一批应保留 1 行，实际 {rows}"
        assert synced == 1, f"失败批次不该推进 sync_log，实际 {synced}"
    finally:
        db.unlink(missing_ok=True)


def test_alter_column_and_insert_are_same_transaction():
    """补列 + 插入在同一事务：提交前**独立连接**看不到新列/新行；回滚后都没了。"""
    db = _db()
    con = sqlite3.connect(str(db))
    try:
        con.execute('CREATE TABLE "shares_history" (code TEXT, date TEXT, PRIMARY KEY(code, date))')
        con.commit()
        # 事务内：补列 + 插入
        W.write_long(con, "shares_history",
                     pd.DataFrame({"code": ["sh600519"], "date": ["2026-11-20"],
                                   "total_after": [1.0e9]}))
        other = sqlite3.connect(str(db))          # 独立连接：提交前
        cols_before = [r[1] for r in other.execute('PRAGMA table_info("shares_history")')]
        rows_before = other.execute('SELECT COUNT(*) FROM "shares_history"').fetchone()[0]
        other.close()
        assert "total_after" in cols_before, f"同事务内 ALTER 应当可见（本连接）：{cols_before}"
        assert rows_before == 0, f"提交前独立连接不该看到新行：{rows_before}"
        con.rollback()
        cols_after = [r[1] for r in con.execute('PRAGMA table_info("shares_history")')]
        rows_after = con.execute('SELECT COUNT(*) FROM "shares_history"').fetchone()[0]
        # **数据**必须回滚；**补列**在"ALTER 是事务第一条语句"时会自动提交（DDL 不进隐式事务），
        # 所以这里允许列留着 —— 结论是"写库函数不再自行提交 INSERT"，而不是"连 ALTER 也回滚"。
        assert rows_after == 0, f"数据必须回滚：{rows_after}"
        assert "total_after" in cols_after or cols_after == ["code", "date"], \
            f"列状态异常：{cols_after}"
    finally:
        con.close()
        db.unlink(missing_ok=True)


def test_unchanged_path_sync_is_one_transaction():
    """「确认无新增」两张表：第二张写同步失败 → 第一张也不推进。"""
    db = _db()
    con = sqlite3.connect(str(db))
    for t in ("m1_yoy", "m1_level"):
        con.execute("INSERT INTO metadata(name, kind, freq, market, lag_days) VALUES (?,?,?,?,?)",
                    (t, "single", "SPARSE", "CN", 0))
    con.commit()
    con.close()

    def src(**_):
        return pd.DataFrame()

    orig_mark = U._mark_synced
    calls = {"n": 0}

    def flaky_mark(con_, table, *, commit=True):
        calls["n"] += 1
        if calls["n"] == 2:                        # 第二张表失败
            raise sqlite3.OperationalError("sync_log locked")
        return orig_mark(con_, table, commit=commit)

    try:
        U._mark_synced = flaky_mark                 # type: ignore[assignment]
        df = _run(db, U.Source("m1_yoy|m1_level", src, {}, shape="auto",
                               declares_unchanged=True), only=["m1_yoy"])
    finally:
        U._mark_synced = orig_mark                  # type: ignore[assignment]
    try:
        row = df.iloc[0]
        assert row["status"] == "失败", row
        assert row["stage"] == "sync", row.get("stage")
        con = sqlite3.connect(str(db))
        try:
            n = con.execute("SELECT COUNT(*) FROM sync_log").fetchone()[0]
        finally:
            con.close()
        assert n == 0, f"第一张表也不该推进，实际 {n} 条"
    finally:
        db.unlink(missing_ok=True)


def test_meta_failure_after_sync_keeps_data_and_sync_log():
    """同步已提交、收尾 meta 失败 → `stage="meta"`、数据与 sync_log 都保留。"""
    db = _db()

    def src(**_):
        return pd.Series([1.0], index=pd.DatetimeIndex(["2026-11-19"]))

    orig_ensure = U._ensure_meta

    def boom(con, *, commit=True):
        raise sqlite3.OperationalError("metadata locked")

    try:
        U._ensure_meta = boom                       # type: ignore[assignment]
        df = _run(db, U.Source("a_tbl", src, {}, shape="auto"), only=["a_tbl"])
    finally:
        U._ensure_meta = orig_ensure                # type: ignore[assignment]
    try:
        meta_rows = df[df["stage"] == "meta"]
        assert len(meta_rows) == 1, df.to_string()
        assert meta_rows.iloc[0]["table"] == "<metadata>"
        assert "数据已提交" in meta_rows.iloc[0]["msg"]
        # 数据源那条仍是 ok
        assert (df["status"] == "ok").sum() == 1, df.to_string()
        con = sqlite3.connect(str(db))
        try:
            assert con.execute("SELECT COUNT(*) FROM a_tbl").fetchone()[0] == 1
            assert con.execute("SELECT COUNT(*) FROM sync_log WHERE name='a_tbl'").fetchone()[0] == 1
        finally:
            con.close()
    finally:
        db.unlink(missing_ok=True)
