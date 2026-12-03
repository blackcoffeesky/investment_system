"""提交 2：同一快照对比（自动单表 / 多表部分失败 / 回填 / 手工写入）。"""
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


def _db() -> Path:
    db = Path(tempfile.gettempdir()) / f"cmp_{uuid.uuid4().hex[:8]}.sqlite"
    con = sqlite3.connect(str(db))
    con.executescript(DATA_DDL)
    con.commit()
    con.close()
    return db


def _snapshot(db: Path, tables: list[str]) -> dict:
    con = sqlite3.connect(str(db))
    out = {}
    for t in tables:
        try:
            out[t] = con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        except sqlite3.OperationalError:
            out[t] = None
    out["__metadata"] = sorted(tuple(r) for r in con.execute(
        "SELECT name, n_rows, start_date, end_date FROM metadata"))
    out["__sync"] = sorted(tuple(r) for r in con.execute(
        "SELECT name FROM sync_log"))
    con.close()
    return out


def _run(db: Path, sources: list, only: list[str], today: str = "2026-11-20"):

    oc, os_ = U.connect, U.load_registry
    try:
        U.connect = lambda *a, **k: oc(db)
        U.load_registry = lambda: fixture_registry(sources)
        return U.run(only=only, today=today, force=True)
    finally:
        U.connect = oc
        U.load_registry = os_


def _report_view(df) -> list[dict]:
    """报告的可比视图（去掉行数以外的波动字段）。"""
    keep = ("table", "status", "rows", "committed", "partial", "tables", "triggered_by")
    return [{k: r.get(k) for k in keep} for r in df.to_dict("records")]


def test_auto_single_table_snapshot_unchanged():
    """自动更新单表：数据 / metadata / sync_log / 报告与迁移前一致。"""
    db = _db()

    def src(**_):
        return pd.Series([1.0, 2.0], index=pd.DatetimeIndex(["2026-11-19", "2026-11-20"]))

    try:
        df = _run(db, [make_source("a_tbl", src, {}, shape="auto")], ["a_tbl"])
        snap = _snapshot(db, ["a_tbl"])
        view = _report_view(df)
        assert snap["a_tbl"] == 2, snap
        assert any(m[0] == "a_tbl" and int(m[1]) == 2 and m[3] == "2026-11-20"
                   for m in snap["__metadata"]), snap["__metadata"]
        assert snap["__sync"] == [("a_tbl",)], snap["__sync"]
        assert view[0]["status"] == "ok" and int(view[0]["rows"]) == 2, view
        assert view[0]["committed"] == {"a_tbl": 2}, view
        assert view[0]["partial"] == [], view
    finally:
        db.unlink(missing_ok=True)


def test_multi_table_partial_failure_snapshot():
    """多表部分失败：第一表落库、第二表原状、报告一致。"""
    db = _db()
    con = sqlite3.connect(str(db))
    for t in ("m1_yoy", "m1_level"):
        con.execute(f'CREATE TABLE "{t}" (date TEXT PRIMARY KEY, value REAL)')
        con.execute("INSERT INTO metadata(name, kind, freq, market, lag_days, end_date)"
                    " VALUES (?,?,?,?,?,?)", (t, "single", "M", "CN", 0, "2026-09-30"))
    con.commit()
    con.close()

    def src(**_):
        return pd.DataFrame({"m1_yoy": pd.Series([1.0], index=pd.DatetimeIndex(["2026-10-31"])),
                             "m1_level": pd.Series([2.0], index=pd.DatetimeIndex(["2026-10-31"]))})

    orig = W.write_multi

    def flaky(con_, table, obj, end=None):
        if table == "m1_level":
            raise sqlite3.OperationalError("simulated")
        return orig(con_, table, obj, end)

    try:
        W.write_multi = flaky
        df = _run(db, [make_source("m1_yoy|m1_level", src, {}, shape="auto")], ["m1_yoy"])
    finally:
        W.write_multi = orig
    try:
        snap = _snapshot(db, ["m1_yoy", "m1_level"])
        view = _report_view(df)
        assert snap["m1_yoy"] == 1 and snap["m1_level"] == 0, snap
        assert view[0]["status"] == "失败", view
        assert int(view[0]["rows"]) == 1, view
        assert view[0]["committed"] == {"m1_yoy": 1}, view
        assert "m1_level" in view[0]["partial"], view
        assert snap["__sync"] == [], snap["__sync"]
    finally:
        db.unlink(missing_ok=True)


def test_backfill_snapshot_unchanged():
    """回填：逐批提交、metadata 与 sync_log 一致。"""
    db = _db()

    def func(*, table, on_chunk, chunk_calls=10, **_):
        for i in range(2):
            on_chunk(pd.DataFrame({"code": ["sh600519"], "date": [f"2026-11-{10 + i:02d}"],
                                   "close": [1.0 + i]}))
        return pd.DataFrame()

    orig_connect, orig_sources = U.connect, U.load_registry
    try:
        U.connect = lambda *a, **k: orig_connect(db)
        U.load_registry = lambda: fixture_registry([make_source("stock_daily", func, {}, shape="long")])
        out = U.backfill("stock_daily", chunk_calls=1)
    finally:
        U.connect = orig_connect
        U.load_registry = orig_sources
    try:
        snap = _snapshot(db, ["stock_daily"])
        assert out["rows"] == 2 and out["chunks"] == 2, out
        assert snap["stock_daily"] == 2, snap
        assert snap["__sync"] == [("stock_daily",)], snap["__sync"]
        meta = [m for m in snap["__metadata"] if m[0] == "stock_daily"]
        assert meta and int(meta[0][1]) == 2 and meta[0][3] == "2026-11-11", meta
    finally:
        db.unlink(missing_ok=True)


def test_manual_write_paths_snapshot_unchanged():
    """手工写入（`write_frame` + `upsert_single`）：数据 + metadata 一次提交。"""
    db = _db()
    try:
        r1 = W.write_frame("t", pd.Series([1.0, 2.0],
                                          index=pd.DatetimeIndex(["2026-11-10", "2026-11-11"])),
                           db_path=db)
        r2 = W.upsert_single("t", "2026-11-12", 3.0, db_path=db)
        snap = _snapshot(db, ["t"])
        assert r1["rows"] == 2 and r2["written"] is True, (r1, r2)
        assert snap["t"] == 3, snap
        meta = [m for m in snap["__metadata"] if m[0] == "t"]
        assert meta and meta[0][2] == "2026-11-10" and meta[0][3] == "2026-11-12", meta
    finally:
        db.unlink(missing_ok=True)
