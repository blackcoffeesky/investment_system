"""`data_health()` 的 NaN 回归：metadata 里 `end_date` 为 NULL 时不能崩。

2026-12-01 真实库上一张 `freq='D'`、`end_date=NULL` 的空表让整个 `data_health()` 抛
`AttributeError: 'NaTType' object has no attribute 'unit'`。

根因：`pandas.read_sql` 把 SQL NULL 读成 `NaN`，而 `NaN` 是**真值** —— `nan or ""` 还是 `nan`，
`str(nan)` = `'nan'` → `pd.Timestamp('nan')` = `NaT` → `trading_days(NaT)` 崩。
"""

from __future__ import annotations

import sqlite3
import tempfile
import uuid
from pathlib import Path

import pandas as pd

from datahub.fin.check import coverage as C


def _db_with(rows: list[tuple[str, str | None, str | None, str | None]]) -> Path:
    """(name, freq, end_date, kind) → 临时库；end_date=None 写成 SQL NULL。"""
    db = Path(tempfile.gettempdir()) / f"cov_{uuid.uuid4().hex[:8]}.sqlite"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE metadata (name TEXT PRIMARY KEY, freq TEXT, lag_days INTEGER,"
                " end_date TEXT, kind TEXT)")
    for name, freq, end, kind in rows:
        con.execute("INSERT INTO metadata(name, freq, lag_days, end_date, kind)"
                    " VALUES (?,?,?,?,?)", (name, freq, 0, end, kind))
    con.commit()
    con.close()
    return db


def _by_table(rows: list[dict]) -> dict[str, dict]:
    return {r["table"]: r for r in rows}


def test_daily_table_with_null_end_date_does_not_crash():
    """`freq='D'` + `end_date=NULL` → 走"空表"分支（empty / alarm），不抛异常。"""
    db = _db_with([("empty_daily", "D", None, "single")])
    try:
        rows = C.data_health("2026-12-01 16:00", path=db)
        item = _by_table(rows)["empty_daily"]
        assert item["empty"] is True, item
        assert item["level"] == "alarm", item
        assert item["actual"] == "", item
        assert "还没有数据" in item["text"], item["text"]
    finally:
        db.unlink(missing_ok=True)


def test_monthly_table_with_null_end_date_does_not_crash():
    """`freq='M'` + `end_date=NULL` 同款（不允许只有 D 才安全）。"""
    db = _db_with([("empty_monthly", "M", None, "single")])
    try:
        rows = C.data_health("2026-12-01 16:00", path=db)
        item = _by_table(rows)["empty_monthly"]
        assert item["empty"] is True, item
        assert item["level"] == "alarm", item
        assert item["freq"] == "M", item
    finally:
        db.unlink(missing_ok=True)


def test_null_lag_days_and_kind_do_not_crash():
    """`lag_days` / `kind` 为 NULL 时也不崩（`int(nan)` 会 ValueError）。"""
    db = _db_with([("t_null_meta", "D", "2026-11-20", None)])
    con = sqlite3.connect(str(db))
    con.execute("UPDATE metadata SET lag_days=NULL WHERE name='t_null_meta'")
    con.commit()
    con.close()
    try:
        rows = C.data_health("2026-12-01 16:00", path=db)
        item = _by_table(rows)["t_null_meta"]
        assert item["lag_days"] == 0, item
        assert item["kind"] == "", item
        assert item["actual"] == "2026-11-20", item
    finally:
        db.unlink(missing_ok=True)


def test_freshness_survives_null_end_date():
    """`freshness()` 同一类取值也不能被 NaN 带崩。"""
    db = _db_with([("empty_daily", "D", None, "single")])
    con = sqlite3.connect(str(db))
    con.execute('CREATE TABLE "empty_daily" (date TEXT PRIMARY KEY, value REAL)')
    con.commit()
    con.close()
    try:
        C.freshness(today="2026-12-01 16:00", path=db)
    finally:
        db.unlink(missing_ok=True)
