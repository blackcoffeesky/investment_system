"""读写缺口确认记录并按观测期匹配。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import cast

import pandas as pd

from datahub.core.conn import connection, transaction
from datahub.core.schema import DATA_SCHEMA_STATEMENTS, _table_exists


def _confirmed_dates(con: sqlite3.Connection) -> pd.DataFrame:
    if not _table_exists(con, "missing"):
        return pd.DataFrame(columns=["name", "date"])
    return cast(pd.DataFrame, pd.read_sql("SELECT name, date FROM missing", con))


def missing_table(path: Path | None = None) -> pd.DataFrame:
    with connection(path, timeout=5.0, readonly=True) as con:
        if not _table_exists(con, "missing"):
            return pd.DataFrame(columns=["name", "date", "reason", "noted_at"])
        return pd.read_sql("SELECT * FROM missing ORDER BY name, date", con)


def ack(name: str, dates: list[str], reason: str = "", path: Path | None = None) -> int:
    """登记已确认的缺口。"""
    now = pd.Timestamp.now().strftime("%Y-%m-%d %H:%M")
    rows = [(name, str(pd.Timestamp(d).date()), reason, now) for d in dates]
    with transaction(path, timeout=5.0) as con:
        for ddl in DATA_SCHEMA_STATEMENTS:
            con.execute(ddl)
        con.executemany(
            "INSERT OR REPLACE INTO missing(name, date, reason, noted_at) VALUES (?,?,?,?)", rows
        )
    return len(rows)


def _period_of(day: str, freq: str) -> object:
    """一个日期属于哪个"期"（`M`/`Q`/`Y`），`D` 原样返回日期字符串。"""
    if freq in ("M", "Q", "Y"):
        return pd.Timestamp(day).to_period({"M": "M", "Q": "Q", "Y": "Y"}[freq])
    return day


def unacked(missing: list[str], acked: set[str], freq: str) -> list[str]:
    """从缺口里**去掉已登记的**（`missing` 表 ack）。

    `D` 按日期匹配，`M`/`Q`/`Y` 按周期匹配。
    """
    if not missing:
        return []
    f = freq.upper()
    if f in ("M", "Q", "Y"):
        acked_p = {_period_of(a, f) for a in acked}
        return [d for d in missing if _period_of(d, f) not in acked_p]
    return [d for d in missing if d not in acked]
