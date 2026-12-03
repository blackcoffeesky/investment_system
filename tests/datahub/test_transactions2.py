"""提交失败与事务回滚回归。"""
from __future__ import annotations

from tests.datahub.update_fixtures import fixture_registry, source as make_source

import importlib
import sqlite3
import tempfile
import uuid
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from datahub.core.schema import DATA_DDL

U = importlib.import_module("datahub.update")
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


def _run(db: Path, src, *, only: list[str], today: str = "2026-11-20"):

    connect = U.connect
    with (
        tempfile.TemporaryDirectory() as logs,
        patch.object(U, "connect", side_effect=lambda: connect(db)),
        patch.object(U, "load_registry", return_value=fixture_registry([src])),
        patch.object(U, "MISSING_DIR", Path(logs)),
    ):
        return U.run(only=only, today=today, force=True)


class _FailCommit:
    """包装连接：第 n 次 `commit()` 抛错（其余透传）。"""

    def __init__(self, con, fail_at: int):
        self._con, self._fail_at, self._n = con, fail_at, 0
        self.rejected = False

    def __getattr__(self, name):
        return getattr(self._con, name)

    def commit(self):
        self._n += 1
        if self._n == self._fail_at:
            self.rejected = True
            raise sqlite3.OperationalError(f"commit #{self._n} rejected")
        return self._con.commit()


def test_commit_failure_after_write_reports_zero():
    """数据单元 `commit()` 抛错 → 报告 rows=0 / committed={}、库里 0 行、sync_log 0。"""
    db = _db()

    def src(**_):
        return pd.Series([1.0, 2.0], index=pd.DatetimeIndex(["2026-11-19", "2026-11-20"]))

    connect = U.connect
    wrapped = None

    def fake_connect():
        nonlocal wrapped
        wrapped = _FailCommit(connect(db), fail_at=1)
        return wrapped

    try:
        with (
            tempfile.TemporaryDirectory() as logs,
            patch.object(U, "connect", side_effect=fake_connect),
            patch.object(U, "load_registry", return_value=fixture_registry([make_source("a_tbl", src, {}, shape="auto")])),
            patch.object(U, "MISSING_DIR", Path(logs)),
        ):
            df = U.run(only=["a_tbl"], today="2026-11-20", force=True)
            assert "commit #1 rejected" in (Path(logs) / "update_failures.log").read_text(encoding="utf-8")

        assert wrapped is not None and wrapped.rejected
        row = df.iloc[0]
        assert row["status"] == "失败" and row["stage"] == "data", row
        assert "commit #1 rejected" in row["msg"], row
        assert int(row["rows"]) == 0 and row["committed"] == {}, row
        with closing(sqlite3.connect(db)) as reader:
            assert reader.execute("SELECT COUNT(*) FROM a_tbl").fetchone() == (0,)
            assert reader.execute("SELECT COUNT(*) FROM sync_log").fetchone() == (0,)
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

    orig_sources = U.load_registry
    try:
        U.connect = fake_connect                     # type: ignore[assignment]
        U.load_registry = lambda: fixture_registry([make_source("stock_daily", func, {}, shape="long")])
        try:
            U.backfill("stock_daily", chunk_calls=1)
        except sqlite3.OperationalError as exc:
            assert str(exc) == "commit #4 rejected"
        else:
            raise AssertionError("batch commit should fail")
    finally:
        U.connect = orig_connect                     # type: ignore[assignment]
        U.load_registry = orig_sources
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


def test_long_writer_rolls_back_probe_row_data_and_added_columns():
    with tempfile.TemporaryDirectory() as directory:
        db = Path(directory) / "long.sqlite"
        with closing(sqlite3.connect(db)) as con:
            con.execute("CREATE TABLE probe (value TEXT)")
            con.execute("CREATE TABLE shares_history (code TEXT, date TEXT, PRIMARY KEY(code, date))")
            con.execute("BEGIN")
            con.execute("INSERT INTO probe VALUES ('pending')")
            assert W.write_long(con, "shares_history", pd.DataFrame({
                "code": ["sh600519"], "date": ["2026-11-20"], "total_after": [1.0e9],
            })) == 1
            assert "total_after" in [r[1] for r in con.execute("PRAGMA table_info(shares_history)")]
            assert con.execute("SELECT COUNT(*) FROM shares_history").fetchone() == (1,)
            con.rollback()
        with closing(sqlite3.connect(db)) as reader:
            assert reader.execute("SELECT COUNT(*) FROM probe").fetchone() == (0,)
            assert reader.execute("SELECT COUNT(*) FROM shares_history").fetchone() == (0,)
            assert [r[1] for r in reader.execute("PRAGMA table_info(shares_history)")] == ["code", "date"]
            assert all(row[1] != "idx_shares_history_date"
                       for row in reader.execute("PRAGMA index_list(shares_history)"))


def test_static_writer_rolls_back_probe_row_and_created_table():
    with tempfile.TemporaryDirectory() as directory:
        db = Path(directory) / "static.sqlite"
        with closing(sqlite3.connect(db)) as con:
            con.execute("CREATE TABLE probe (value TEXT)")
            con.execute("BEGIN")
            con.execute("INSERT INTO probe VALUES ('pending')")
            assert W.write_static(con, "company", pd.DataFrame({
                "code": ["sh600519"], "name": ["Example"],
            })) == 1
            assert con.execute("SELECT name FROM company").fetchone() == ("Example",)
            con.rollback()
        with closing(sqlite3.connect(db)) as reader:
            assert reader.execute("SELECT COUNT(*) FROM probe").fetchone() == (0,)
            assert reader.execute("SELECT name FROM sqlite_master WHERE name='company'").fetchone() is None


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
        df = _run(db, make_source("m1_yoy|m1_level", src, {}, shape="auto",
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

    orig_ensure = U.ensure_metadata

    def boom(con, *, commit=True):
        raise sqlite3.OperationalError("metadata locked")

    try:
        U.ensure_metadata = boom                       # type: ignore[assignment]
        df = _run(db, make_source("a_tbl", src, {}, shape="auto"), only=["a_tbl"])
    finally:
        U.ensure_metadata = orig_ensure                # type: ignore[assignment]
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


def test_intake_load_rolls_back_rows_when_metadata_refresh_fails():
    cli = importlib.import_module("datahub.fin.intake.cli")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        db, raw = root / "intake.sqlite", root / "input.csv"
        raw.touch()
        with closing(sqlite3.connect(db)) as con, con:
            con.executescript(DATA_DDL)
            con.execute("CREATE TABLE sample (date TEXT PRIMARY KEY, value REAL)")
            con.execute("INSERT INTO sample VALUES ('2026-11-19', 1)")
            con.execute("INSERT INTO metadata(name,start_date,end_date) VALUES "
                        "('sample','2026-11-19','2026-11-19')")

        rows = pd.Series([2.0], index=pd.DatetimeIndex(["2026-11-20"]))
        src = SimpleNamespace(table="sample", freq="D", note="", parser=lambda _: rows)
        def fail_refresh(con, *, commit):
            assert not commit
            assert con.execute("SELECT COUNT(*) FROM sample").fetchone() == (2,)
            raise sqlite3.OperationalError("simulated metadata failure")

        with (
            patch.object(cli, "SOURCES", {"fixture": src}),
            patch.object(cli, "_existing", return_value=pd.Series(dtype=float)),
            patch.object(cli, "_connect", side_effect=lambda: sqlite3.connect(db)),
            patch.object(cli, "CLEAN_DIR", root / "clean"),
        ):
            with patch.object(cli, "refresh_metadata", side_effect=fail_refresh):
                try:
                    cli.run("fixture", str(raw), load=True)
                except sqlite3.OperationalError as exc:
                    assert str(exc) == "simulated metadata failure"
                else:
                    raise AssertionError("metadata refresh should fail")
            with closing(sqlite3.connect(db)) as reader:
                assert reader.execute("SELECT date, value FROM sample").fetchall() == [("2026-11-19", 1.0)]
                assert reader.execute("SELECT end_date FROM metadata WHERE name='sample'").fetchone() == ("2026-11-19",)
            assert cli.run("fixture", str(raw), load=True) == 0
        with closing(sqlite3.connect(db)) as reader:
            assert reader.execute("SELECT COUNT(*) FROM sample").fetchone() == (2,)
            assert reader.execute("SELECT end_date FROM metadata WHERE name='sample'").fetchone() == ("2026-11-20",)
