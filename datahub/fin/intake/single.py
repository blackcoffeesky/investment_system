"""日期为主键的单值表差异比较。"""

import sqlite3

import pandas as pd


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
