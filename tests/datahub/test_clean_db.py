"""干净库（无 shares_history 表）上的端到端测试。

2026-11-29 服务器报 `OperationalError: no such table: shares_history`：
源的增量逻辑要读"库里最新一条 event 的日期"，表不存在时直接抛。
**本地永远测不到**（我的库一直有表）——换机器/灾难恢复/新环境才是真实场景。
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
A = importlib.import_module("datahub.sources.api.akshare")


def _fresh_db(with_company: bool = True) -> Path:
    """全新库：只有 DATA_DDL（**没有** shares_history 表）。"""
    path = Path(tempfile.gettempdir()) / f"dh_clean_{uuid.uuid4().hex[:8]}.sqlite"
    con = sqlite3.connect(str(path))
    con.executescript(DATA_DDL)
    if with_company:
        W.ensure_tables(con, ["company"])          # static 表也是按需建的
        for c in ("bj920000", "sz000001", "sh600519"):
            con.execute("INSERT INTO company(code, name) VALUES (?, ?)", (c, c))
    con.commit()
    con.close()
    return path


def test_ensure_tables_creates_long_table():
    """`ensure_tables` 必能把 long 表按 schema 建出来。"""
    db = _fresh_db(with_company=False)
    try:
        con = sqlite3.connect(str(db))
        try:
            W.ensure_tables(con, ["shares_history"])
            cols = [r[1] for r in con.execute("PRAGMA table_info(shares_history)")]
        finally:
            con.close()
        assert cols[:2] == ["code", "date"], cols
        for c in ("event_code", "event_type", "delta_total", "total_after", "float_after"):
            assert c in cols, (c, cols)
    finally:
        db.unlink(missing_ok=True)


def test_share_change_on_clean_db_treats_missing_table_as_empty():
    """**核心**：表不存在时源不能抛，要当空库全量抓。

    把 `_share_change_one` 换成桩（不联网），只验证"取增量起点"那一步不炸，
    且起点回落到 `start`（说明它认为"库里一条都没有"）。
    """

    db = _fresh_db()
    import datahub.core.conn as conn_mod

    # `akshare.share_change` 里是 `from datahub.core.conn import connect`（函数内 import）
    # → 必须 patch **模块属性**，不是 `U.connect`
    orig_connect = conn_mod.connect
    orig_one = A._share_change_one
    calls: list[tuple[str, str]] = []

    def fake_one(raw_code: str, start: str, end: str) -> pd.DataFrame:
        calls.append((raw_code, start))
        return pd.DataFrame({
            "code": [A._prefixed(raw_code)], "date": ["2026-11-27"],
            "event_type": ["转增"], "event_code": ["015011"],
            "total_after": [1.0e8], "float_after": [1.0e8], "delta_total": [None],
        })

    try:
        conn_mod.connect = lambda *a, **k: orig_connect(db)   # type: ignore[assignment]
        A._share_change_one = fake_one                          # type: ignore[assignment]
        df = A.share_change(start="1990-01-01", end="2026-11-29")
    finally:
        conn_mod.connect = orig_connect                     # type: ignore[assignment]
        A._share_change_one = orig_one                          # type: ignore[assignment]

    try:
        assert len(calls) == 3, calls
        assert all(s == "1990-01-01" for _, s in calls), calls   # 空库 → 从 start 抓
        assert len(df) == 3
    finally:
        db.unlink(missing_ok=True)


def test_run_creates_table_before_source_reads_it():
    """`run()` 在源跑之前建表：源里 `SELECT ... FROM shares_history` 不能炸。"""
    db = _fresh_db()
    seen: dict = {}

    def probe_source(**_):
        from datahub.core.conn import connect

        con = connect()
        try:
            seen["rows"] = con.execute("SELECT COUNT(*) FROM shares_history").fetchone()[0]
        finally:
            con.close()
        return pd.DataFrame({"code": ["sz000001"], "date": ["2026-11-27"],
                             "total_after": [1.0e9], "event_type": ["转增"]})

    import datahub.core.conn as conn_mod

    orig_connect = U.connect
    orig_conn_mod = conn_mod.connect
    orig_sources = U.load_registry
    try:
        # 两个目标都要 patch：
        # - `run()` 用 **update 模块级** `connect`
        # - 替身源里是 `from datahub.core.conn import connect`（函数内 import）→ 模块属性
        U.connect = lambda *a, **k: orig_connect(db)          # type: ignore[assignment]
        conn_mod.connect = lambda *a, **k: orig_conn_mod(db)  # type: ignore[assignment]
        U.load_registry = lambda: fixture_registry([make_source("shares_history", probe_source, {}, shape="long",
                              enabled=False)])
        df = U.run(only=["shares_history"], force=True, start="2026-11-27",
                   end="2026-11-27")
    finally:
        U.connect = orig_connect                              # type: ignore[assignment]
        conn_mod.connect = orig_conn_mod                      # type: ignore[assignment]
        U.load_registry = orig_sources
    try:
        assert seen.get("rows") == 0, seen      # 表存在且为空（不是"不存在"）
        assert len(df) == 1 and df.iloc[0]["status"] == "ok", df.to_string()
    finally:
        db.unlink(missing_ok=True)
