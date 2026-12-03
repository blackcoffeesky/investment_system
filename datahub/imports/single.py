"""日期为主键的单值表差异比较。"""

import sqlite3

import pandas as pd

from datahub.core.schema import DATA_SCHEMA_STATEMENTS
from datahub.core.metadata_maintenance import ensure_metadata, refresh_metadata
from datahub.core.write import write_multi


def single_value_differences(
    con: sqlite3.Connection | None,
    tables: dict[str, pd.DataFrame],
    *,
    tolerance: float = 1e-9,
) -> dict[str, pd.DataFrame]:
    changes = {}
    for table, frame in tables.items():
        exists = con is not None and con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone() is not None
        if con is None or not exists:
            changes[table] = frame.copy()
            continue
        old = pd.read_sql_query(f'SELECT date,value FROM "{table}"', con).set_index("date")
        previous = frame["date"].dt.strftime("%Y-%m-%d").map(old["value"])
        changed = previous.isna() | (frame["value"].sub(previous).abs() > tolerance)
        changes[table] = frame.loc[changed].reset_index(drop=True)
    return changes


def write_holdings(con: sqlite3.Connection, changes: dict[str, pd.DataFrame], *,
                   table: str, freq: str, note: str) -> dict[str, int]:
    """在调用方事务里更新持仓和覆盖元数据。"""
    rows = changes[table]
    for statement in DATA_SCHEMA_STATEMENTS:
        con.execute(statement)
    count = write_multi(con, table, rows.set_index("date")["value"],
                        rows["date"].max().date().isoformat())
    con.execute(
        "INSERT OR IGNORE INTO metadata(name, display, freq, unit, start_date, end_date,"
        " n_rows, note, kind, columns, market, lag_days) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (table, table, freq, "吨", "", "", 0, note, "single", "", "NONE", 45),
    )
    con.execute("UPDATE metadata SET freq=?, note=? WHERE name=?", (freq, note, table))
    ensure_metadata(con, commit=False)
    refresh_metadata(con, commit=False)
    return {table: count}
