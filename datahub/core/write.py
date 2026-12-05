"""datahub 的写入口：**所有表写入的实现**都在这里。

职责边界：

- 这些函数**接收连接、不提交**——事务边界由调用方（`update.run` / `backfill` /
  `intake.cli` / 服务层写入口）决定；
- `update.py` 只管"选源、调源、提交、报告、元数据全库维护"。

包含：

| 函数 | 用途 |
|---|---|
| `write_multi(con, table, obj, end)` | multi 表的整列 upsert（原 `update._write`） |
| `write_long` / `write_static` / `write_eav` | long / static / EAV 表 |
| `ensure_tables(con, tables)` | 按 schema 建表 + 补列（幂等） |
| `upsert_single` / `write_frame` | 服务层与 intake 的单值/整表入口（自有事务） |
"""


from __future__ import annotations

import sqlite3
import sys

import pandas as pd

from pathlib import Path

from datahub.core.conn import transaction
from datahub.core.schema import DATA_SCHEMA_STATEMENTS
from datahub.core.read import (LONG_SCHEMAS, STATIC_SCHEMAS, _long_columns,
                             _static_columns)


def _table_exists(con, table: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    return bool(row)


def _ensure_table(con, table: str) -> None:
    if not _table_exists(con, table):
        con.execute(f'CREATE TABLE "{table}"(date TEXT PRIMARY KEY, value REAL)')


def _bump_meta(con, table: str) -> None:
    """把 metadata 的 start/end_date 同步成表里的实际范围。

    ⚠️ **用调用方的连接**（不再自己 `transaction()`）：数据和 metadata 必须在
    **同一个事务**里，否则会出现"数据已提交、metadata 没更新"的窗口。
    """
    row = con.execute(
        f'SELECT MIN(date), MAX(date) FROM "{table}"').fetchone()
    if not row or not row[0]:
        return
    exists = con.execute("SELECT 1 FROM metadata WHERE name=?", (table,)).fetchone()
    if not exists:
        con.execute(
            "INSERT INTO metadata(name, kind, market, freq, lag_days,"
            " start_date, end_date) VALUES (?,?,?,?,?,?,?)",
            (table, "single", "CN", "M", 0, row[0], row[1]))
        return
    con.execute(
        "UPDATE metadata SET start_date=?, end_date=? WHERE name=?",
        (row[0], row[1], table))


def upsert_single(table: str, date: str, value: float | str,
                  *, overwrite: bool = True, db_path: Path | None = None) -> dict:
    """写一个 (date, value)。返回 {before, after, written}。"""
    from datetime import datetime

    try:
        ts = pd.Timestamp(date)
    except (ValueError, TypeError) as e:
        raise ValueError(f"日期无法解析：{date}") from e
    if pd.isna(ts):
        raise ValueError(f"日期无法解析：{date}")
    d = ts.normalize()  # pyright: ignore[reportAttributeAccessIssue]
    try:
        v = float(value)
    except (TypeError, ValueError) as e:
        raise ValueError(f"数值无法解析：{value}") from e

    with transaction(db_path) as con:
        _ensure_table(con, table)
        row = con.execute(
            f'SELECT value FROM "{table}" WHERE date=?', (str(d.date()),)).fetchone()
        before = None if row is None else float(row[0])
        if before is not None and not overwrite:
            raise ValueError(f"{table} 在 {d.date()} 已有值 {before}，不允许覆盖")

        con.execute(
            f'INSERT INTO "{table}"(date, value) VALUES (?,?) '
            f'ON CONFLICT(date) DO UPDATE SET value=excluded.value',
            (str(d.date()), v))

        # 元数据若缺这一行就补一个
        exists = con.execute("SELECT 1 FROM metadata WHERE name=?", (table,)).fetchone()
        if not exists:
            con.execute(
                "INSERT INTO metadata(name, kind, market, freq, lag_days, start_date, end_date)"
                " VALUES (?,?,?,?,?,?,?)",
                (table, "single", "CN", "M", 0, str(d.date()), str(d.date())))
        con.execute(
            "UPDATE metadata SET start_date=MIN(COALESCE(start_date,?), ?),"
            " end_date=MAX(COALESCE(end_date,?), ?) WHERE name=?",
            (str(d.date()), str(d.date()), str(d.date()), str(d.date()), table))
        _bump_meta(con, table)          # **同一事务**：metadata 失败 → 数据也回滚
    return {"table": table, "date": str(d.date()), "before": before,
            "after": v, "written": True}


def write_frame(table: str, frame: pd.DataFrame | pd.Series,
                *, db_path: Path | None = None) -> dict:
    """整表写入（intake parser 的产物）。date 做索引，value 为单列或首列。"""
    if isinstance(frame, pd.Series):
        s = frame
    else:
        if frame.empty:
            return {"table": table, "rows": 0}
        idx = frame.index if isinstance(frame.index, pd.DatetimeIndex) else frame.iloc[:, 0]
        col = frame.iloc[:, 0] if not isinstance(frame.index, pd.DatetimeIndex) else frame.iloc[:, 0]
        s = pd.Series(col.to_numpy(), index=pd.to_datetime(idx))

    rows = [(str(pd.Timestamp(str(i)).date()), float(v)) for i, v in s.dropna().items()]
    if not rows:
        return {"table": table, "rows": 0}

    with transaction(db_path) as con:
        _ensure_table(con, table)
        con.executemany(
            f'INSERT INTO "{table}"(date, value) VALUES (?,?) '
            f'ON CONFLICT(date) DO UPDATE SET value=excluded.value', rows)
        _bump_meta(con, table)          # **同一事务**：metadata 失败 → 数据也回滚
    return {"table": table, "rows": len(rows)}



def _column_counts(con: sqlite3.Connection, table: str,
                   cols: list[str]) -> dict[str, int]:
    """各列当前的非空行数（列不存在时记 0）。写前调用，用于"列熔断"。"""
    out: dict[str, int] = {}
    for c in cols:
        try:
            out[c] = int(con.execute(f'SELECT COUNT("{c}") FROM "{table}"').fetchone()[0])
        except sqlite3.OperationalError:
            out[c] = 0
    return out


def _warn_column_loss(con: sqlite3.Connection, table: str,
                      before: dict[str, int]) -> list[str]:
    """**列熔断**：本次写入把某列从"大量有值"变成"全空"时，大声报警。

    整列从"大量有值"变成全空**不可能是正常业务**，只可能是源缺列 / 写路径错，
    所以宁可吵（事后才发现是补不回历史的）。
    """
    n = int(con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
    if n == 0:
        return []
    lost: list[str] = []
    for c, old in before.items():
        if old <= 0 or old <= n * 0.5:
            continue
        now = _column_counts(con, table, [c])[c]
        if now == 0:
            lost.append(c)
            print(f"[列熔断] {table}.{c} 非空 {old} → 0（本次写入把这一列清空了！"
                  f"源是不是没返回这一列？）", file=sys.stderr)
    return lost


def write_multi(con: sqlite3.Connection, table: str, obj, end: str | None) -> int:
    """Upsert dated series or columns. A None cutoff means the caller already filtered."""
    if isinstance(obj, pd.Series):
        s = obj.dropna()
        s.index = pd.to_datetime(s.index)
        if end is not None:
            s = s[s.index <= pd.Timestamp(end)]
        con.execute(f'CREATE TABLE IF NOT EXISTS "{table}" (date TEXT PRIMARY KEY, value REAL)')
        rows = [(str(i.date()), float(v)) for i, v in s.items()]
        con.executemany(f'INSERT OR REPLACE INTO "{table}"(date, value) VALUES (?,?)', rows)
        return len(rows)

    df = obj.copy()
    df.index = pd.to_datetime(df.index)
    if end is not None:
        df = df[df.index <= pd.Timestamp(end)]
    df = df.dropna(how="all")
    cols = [str(c) for c in df.columns]
    ddl = ", ".join(f'"{c}" REAL' for c in cols)
    con.execute(f'CREATE TABLE IF NOT EXISTS "{table}" (date TEXT PRIMARY KEY, {ddl})')

    # 源返回的列可能变多或变少（ETF 名单会增删）——补齐缺列，按显式列名插入。
    existing = [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]
    for c in cols:
        if c not in existing:
            con.execute(f'ALTER TABLE "{table}" ADD COLUMN "{c}" REAL')
    col_sql = ", ".join(f'"{c}"' for c in cols)
    ph = ",".join("?" * (len(cols) + 1))
    rows = [(str(i.date()), *[None if pd.isna(v) else float(v) for v in r])
            for i, r in df.iterrows()]
    # ⚠️ **不能**用 `INSERT OR REPLACE`：REPLACE = 删旧行 + 插新行，**本次没返回的列会变成
    # NULL**（`csi_all.amount` / `turnover` 就是这样从 3503 清成 0 的）
    # （`index_tx` 只回 5 列）。改成 `ON CONFLICT(date) DO UPDATE SET`：只更新本次返回的列。
    before = _column_counts(con, table, cols)
    con.executemany(
        f'INSERT INTO "{table}" (date, {col_sql}) VALUES ({ph}) '
        f'ON CONFLICT(date) DO UPDATE SET '
        + ", ".join(f'"{c}"=excluded."{c}"' for c in cols), rows)
    _warn_column_loss(con, table, before)
    return len(rows)


def write_dated_series(con: sqlite3.Connection, table: str, frame: pd.DataFrame) -> int:
    return write_multi(con, table, frame.set_index("date")["value"], end=None)


def write_dated_wide(con: sqlite3.Connection, table: str, frame: pd.DataFrame) -> int:
    return write_multi(con, table, frame.set_index("date"), end=None)


def write_long(con: sqlite3.Connection, table: str, df: pd.DataFrame) -> int:
    """写 long 表（upsert）。df 需含 code / date 及已登记字段。"""
    con.execute(_ddl_long(table))
    # 补列与插入**同一事务**是合法的（实测：回滚会把 `ALTER TABLE` 加的列一起撤掉），
    # 所以这里**不提交**——事务边界由调用方决定。
    _ensure_long_columns(con, table)
    con.execute(f'CREATE INDEX IF NOT EXISTS "idx_{table}_date" ON "{table}"(date)')
    cols = _long_columns(table)
    use = ["code", "date"] + [c for c in cols if c in df.columns]
    frame = df[use].copy()
    frame["date"] = pd.to_datetime(frame["date"]).dt.strftime("%Y-%m-%d")
    sql = (f'INSERT INTO "{table}" ({", ".join(use)}) '
           f'VALUES ({", ".join("?" * len(use))}) '
           f'ON CONFLICT(code, date) DO UPDATE SET '
           + ", ".join(f"{c}=excluded.{c}" for c in use[2:]))
    con.executemany(sql, frame.itertuples(index=False, name=None))
    return len(frame)


def write_static(con: sqlite3.Connection, table: str, df: pd.DataFrame) -> int:
    """写 static 表（按 code upsert）。"""
    con.execute(_ddl_static(table))
    cols = _static_columns(table)
    use = ["code"] + [c for c in cols if c in df.columns]
    frame = df[use].copy()
    sql = (f'INSERT INTO "{table}" ({", ".join(use)}) '
           f'VALUES ({", ".join("?" * len(use))}) '
           f'ON CONFLICT(code) DO UPDATE SET '
           + ", ".join(f"{c}=excluded.{c}" for c in use[1:]))
    con.executemany(sql, frame.itertuples(index=False, name=None))
    return len(frame)


def write_eav(con: sqlite3.Connection, table: str, df: pd.DataFrame) -> int:
    """写 **EAV** 表（如 `finances`）：主键 `(thscode, report, abilities, index_id)`。

    为什么不复用 `write_long`：long 的主键是 `(code, date)`，而 EAV 没有日期轴、
    主键是 4 列；`value` 是 **TEXT**（接口返回的是字符串 `"89.12000000"`，
    保持原样入库，避免浮点往返丢精度）。
    """
    cols = ["thscode", "report", "abilities", "index_id", "value"]
    use = [c for c in cols if c in df.columns]
    if "value" in use:
        df = df.copy()
        df["value"] = df["value"].astype(str)
    sql = (f'INSERT INTO "{table}" ({", ".join(use)}) '
           f'VALUES ({", ".join("?" * len(use))}) '
           f'ON CONFLICT(thscode, report, abilities, index_id) DO UPDATE SET '
           + ", ".join(f"{c}=excluded.{c}" for c in use[3:]))
    con.executemany(sql, df[use].itertuples(index=False, name=None))
    return len(df)


def ensure_tables(con: sqlite3.Connection, tables: list[str]) -> list[str]:
    """抓取前初始化已登记的表结构，提交独立的初始化事务。"""
    if con.in_transaction:
        raise sqlite3.ProgrammingError("ensure_tables 需要没有挂起事务的连接")
    made = [table for table in tables if table in LONG_SCHEMAS or table in STATIC_SCHEMAS]
    if not made:
        return made
    con.execute("BEGIN")
    try:
        for table in made:
            if table in LONG_SCHEMAS:
                con.execute(_ddl_long(table))
                _ensure_long_columns(con, table)
            else:
                con.execute(_ddl_static(table))
        con.commit()
    except Exception:
        con.rollback()
        raise
    return made


def _ensure_long_columns(con: sqlite3.Connection, table: str) -> list[str]:
    """给**已存在**的 long 表补上 `LONG_SCHEMAS` 里新登记的列（幂等）。

    `CREATE TABLE IF NOT EXISTS` 对老库什么都不做，所以加列必须显式 ALTER，
    否则新列永远写不进去（`write_long` 按 schema 拼列名 → no such column）。
    """
    have = {r[1] for r in con.execute(f'PRAGMA table_info("{table}")')}
    added: list[str] = []
    for col, typ in LONG_SCHEMAS[table].items():
        if col not in have:
            con.execute(f'ALTER TABLE "{table}" ADD COLUMN "{col}" {typ}')
            added.append(col)
    return added


def _ddl_long(table: str) -> str:
    cols = ", ".join(f"{c} {t}" for c, t in LONG_SCHEMAS[table].items())
    return (f'CREATE TABLE IF NOT EXISTS "{table}" (\n'
            f'    code TEXT NOT NULL,\n    date TEXT NOT NULL,\n'
            f'    {cols},\n    PRIMARY KEY (code, date))\n')


def _ddl_static(table: str) -> str:
    cols = ", ".join(f"{c} {t}" for c, t in STATIC_SCHEMAS[table].items())
    return (f'CREATE TABLE IF NOT EXISTS "{table}" (\n'
            f'    code TEXT PRIMARY KEY,\n    {cols}\n)')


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
    from datahub.core.metadata_maintenance import ensure_metadata, refresh_metadata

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
