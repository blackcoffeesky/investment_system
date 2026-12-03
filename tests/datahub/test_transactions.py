"""事务边界：谁提交、失败保留什么、`stage` 怎么报。

钉住的规则：

- **数据单元**由 `run()` 提交（writer / `_write` 都不自己提交）；
  **同步单元**（`sync_log` + `metadata.note`）一次提交，且**不推进**失败源的节流。
- 写失败要 `rollback()` 当前未提交单元——**不能**被下一个源的提交带进库。
- 数据已提交、后续步骤失败 → **`rows` = 已提交行数**，`stage` 说明卡在哪一步。
"""

from __future__ import annotations

from tests.datahub.update_fixtures import fixture_registry, source as make_source

import importlib
import sqlite3
import tempfile
import uuid
from pathlib import Path

import pandas as pd

from datahub.core.schema import DATA_DDL

U = importlib.import_module("datahub.update")
W = importlib.import_module("datahub.core.write")


def _fresh_db() -> Path:
    db = Path(tempfile.gettempdir()) / f"dh_tx_{uuid.uuid4().hex[:8]}.sqlite"
    con = sqlite3.connect(str(db))
    con.executescript(DATA_DDL)
    W.ensure_tables(con, ["company"])
    for name in ("a_tbl", "b_tbl"):
        con.execute(f'CREATE TABLE IF NOT EXISTS "{name}" (date TEXT PRIMARY KEY, value REAL)')
    con.commit()
    con.close()
    return db


def _run(db: Path, sources: list, *, only: list[str], today: str = "2026-11-20", force=True):

    orig_connect, orig_sources = U.connect, U.load_registry
    try:
        U.connect = lambda *a, **k: orig_connect(db)      # type: ignore[assignment]
        U.load_registry = lambda: fixture_registry(sources)
        return U.run(only=only, today=today, force=force)
    finally:
        U.connect = orig_connect                          # type: ignore[assignment]
        U.load_registry = orig_sources


def _count(db: Path, table: str) -> int:
    con = sqlite3.connect(str(db))          # **独立连接**：看真实落库状态
    try:
        return int(con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
    finally:
        con.close()


def test_failed_write_is_rolled_back_and_not_carried_by_next_source():
    """源 A 写入后、提交前失败 → A 的数据不该被源 B 的提交带进库。"""
    db = _fresh_db()

    def bad(**_):
        return pd.Series([1.0], index=pd.DatetimeIndex(["2026-11-19"]))

    def good(**_):
        return pd.Series([2.0], index=pd.DatetimeIndex(["2026-11-19"]))

    orig_write = W.write_multi

    def flaky(con, table, obj, end=None):
        if table == "a_tbl":
            # 模拟"写进去了但提交前失败"
            con.execute('INSERT INTO a_tbl(date, value) VALUES (?, ?)', ("2026-11-19", 1.0))
            raise RuntimeError("boom before commit")
        return orig_write(con, table, obj, end)

    try:
        W.write_multi = flaky                                        # type: ignore[assignment]
        df = _run(db, [make_source("a_tbl", bad, {}, shape="auto"),
                       make_source("b_tbl", good, {}, shape="auto")], only=["a_tbl", "b_tbl"])
    finally:
        W.write_multi = orig_write                                   # type: ignore[assignment]
    try:
        assert _count(db, "a_tbl") == 0, "失败源的写入被带进库了"
        assert _count(db, "b_tbl") == 1, "下一个源应正常提交"
        failed = df[df["status"] == "失败"].iloc[0]
        assert failed["stage"] == "data", failed.get("stage")
        assert "已回滚" in failed["msg"], failed["msg"]
    finally:
        db.unlink(missing_ok=True)


def test_sync_failure_after_data_commit_reports_rows_and_stage():
    """数据已提交、`_mark_synced` 抛错 → `rows` = 已提交行数、`stage="sync"`、重跑能推进。"""
    db = _fresh_db()

    def src(**_):
        return pd.Series([1.0], index=pd.DatetimeIndex(["2026-11-19"]))

    orig_mark = U._mark_synced
    state = {"fail": True}

    def flaky_mark(con, table, *, commit=True):
        if state["fail"]:
            state["fail"] = False
            raise sqlite3.OperationalError("sync_log locked")
        return orig_mark(con, table, commit=commit)

    try:
        U._mark_synced = flaky_mark                             # type: ignore[assignment]
        df = _run(db, [make_source("a_tbl", src, {}, shape="auto")], only=["a_tbl"])
        # 数据已提交 → 第二次重跑不会重复写，且能把 sync_log 补上
        df2 = _run(db, [make_source("a_tbl", src, {}, shape="auto")], only=["a_tbl"])
    finally:
        U._mark_synced = orig_mark                              # type: ignore[assignment]
    try:
        row = df.iloc[0]
        assert row["status"] == "失败", row
        assert int(row["rows"]) == 1, f"数据已提交，rows 不该是 0：{row['rows']}"
        assert row["stage"] == "sync", row.get("stage")
        assert "数据已提交" in row["msg"], row["msg"]
        assert _count(db, "a_tbl") == 1, "数据应当留着"
        assert df2.iloc[0]["status"] == "ok", df2.iloc[0]
        con = sqlite3.connect(str(db))
        synced = con.execute("SELECT COUNT(*) FROM sync_log WHERE name='a_tbl'").fetchone()[0]
        con.close()
        assert synced == 1, "重跑应把 sync_log 补上"
    finally:
        db.unlink(missing_ok=True)


def test_backfill_keeps_committed_batches_and_resumes():
    """`backfill` 中断 → 已提交批次保留；续跑后数据与 metadata 一致。"""
    db = _fresh_db()

    def batch_src(**_kw):
        raise AssertionError("不该走到这里：backfill 应通过 on_chunk 落库")

    def make_func(rounds: int, fail_at: int | None = None):
        def func(*, table, on_chunk, chunk_calls=10, **_):
            for i in range(rounds):
                if fail_at is not None and i == fail_at:
                    raise RuntimeError("interrupted")
                on_chunk(pd.DataFrame({"code": ["sh600519", "sz000001"],
                                       "date": [f"2026-11-{10 + i:02d}"] * 2,
                                       "close": [1.0, 2.0]}))
            return pd.DataFrame()
        return func

    orig_sources, orig_connect = U.load_registry, U.connect
    try:
        U.connect = lambda *a, **k: orig_connect(db)             # type: ignore[assignment]
        U.load_registry = lambda: fixture_registry([make_source("stock_daily", make_func(2, fail_at=1), {}, shape="long")])
        try:
            U.backfill("stock_daily", chunk_calls=1)
        except Exception:  # noqa: BLE001  中断由调用方感知
            pass
        first = sqlite3.connect(str(db))
        n1 = first.execute("SELECT COUNT(*) FROM stock_daily").fetchone()[0]
        first.close()
        assert n1 == 2, f"第一批应已提交（2 行），实际 {n1}"

        U.load_registry = lambda: fixture_registry([make_source("stock_daily", make_func(2), {}, shape="long")])
        U.backfill("stock_daily", chunk_calls=1)
    finally:
        U.connect = orig_connect                                 # type: ignore[assignment]
        U.load_registry = orig_sources
    try:
        con = sqlite3.connect(str(db))
        n = con.execute("SELECT COUNT(*) FROM stock_daily").fetchone()[0]
        meta = con.execute("SELECT n_rows, end_date FROM metadata WHERE name='stock_daily'").fetchone()
        synced = con.execute("SELECT COUNT(*) FROM sync_log WHERE name='stock_daily'").fetchone()[0]
        con.close()
        assert n == 4, f"续跑后应有 4 行，实际 {n}"
        assert meta and int(meta[0]) == 4, f"metadata.n_rows 应同步到 4：{meta}"
        assert meta[1] == "2026-11-11", f"metadata.end_date 应是最后一批：{meta[1]}"
        assert synced == 1, "sync_log 应有记录"
    finally:
        db.unlink(missing_ok=True)
