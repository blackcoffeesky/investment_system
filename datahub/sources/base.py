"""跨来源的清洗与现有数据查询助手。"""

from __future__ import annotations

from typing import Any, Callable

import pandas as pd

from datahub.core.read import LONG_SCHEMAS
from datahub.core.write import write_dated_series
from datahub.registration import BUSINESS_TARGET, Dataset


def _clip(s: pd.Series, start: str, end: str) -> pd.Series:
    s = s.dropna()
    return s.loc[(s.index >= pd.Timestamp(start)) & (s.index <= pd.Timestamp(end))]


def history_start(start: str, end: str, tables: tuple[str, ...], *, days: int,
                  cold_start: str = "2016-01-01") -> str:
    """Map a request window to the source's observation-date lookback."""
    from datahub.core.conn import connection, database_path

    if not database_path().is_file():
        return min(start, cold_start)
    with connection(readonly=True) as con:
        for table in tables:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                return min(start, cold_start)
            if not con.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone():
                return min(start, cold_start)
    return min(start, str((pd.Timestamp(end) - pd.Timedelta(days=days)).date()))


def observation_dates(index: pd.Index) -> pd.DatetimeIndex:
    if pd.api.types.is_numeric_dtype(index.dtype):
        raise ValueError("日期须为日期或日期字符串")
    dates = pd.DatetimeIndex(pd.to_datetime(index, errors="raise"))
    if dates.hasnans or dates.tz is not None or not (dates == dates.normalize()).all():
        raise ValueError("日期须为无时区自然日")
    return dates


def dated_values(frame: pd.DataFrame) -> pd.DataFrame:
    """Normalize a provider's dated numeric columns while preserving its missing cells."""
    dates = observation_dates(frame.index)
    if dates.has_duplicates:
        raise ValueError("日期重复")
    values = frame.apply(pd.to_numeric, errors="raise").astype(float)
    for column in values:
        if values[column].isin((float("inf"), float("-inf"))).any():
            raise ValueError(f"{column} 包含非有限数值")
    values.index = dates.rename("date")
    return values.reset_index()


def dated_series(content: pd.Series) -> pd.DataFrame:
    if not isinstance(content, pd.Series):
        raise ValueError("单值源须返回带日期索引的 Series")
    return dated_values(content.to_frame("value"))


def series_dataset(table: str) -> Dataset:
    return Dataset(table, (BUSINESS_TARGET,), (table,), dated_series,
                   inputs=("standard",), write_table=write_dated_series)


def valid_stock_codes(codes: pd.Series) -> bool:
    return bool(codes.astype("string").str.fullmatch(r"(?:sh|sz|bj)[0-9]{6}", na=False).all())


def long_observations(content: pd.DataFrame, *, table: str,
                      required: tuple[str, ...]) -> pd.DataFrame:
    if (not isinstance(content, pd.DataFrame) or not content.columns.is_unique
            or not {"code", "date", *required} <= set(content.columns)):
        raise ValueError(f"{table} 需要 code、date 和 {', '.join(required)}")
    schema = LONG_SCHEMAS[table]
    fields = [field for field in schema if field in content]
    normalized = content[["code", "date", *fields]].copy()
    if not valid_stock_codes(normalized["code"]):
        raise ValueError(f"{table} 标的须为交易所前缀加六位代码")
    normalized["date"] = observation_dates(pd.Index(normalized["date"]))
    if normalized.duplicated(["code", "date"]).any():
        raise ValueError(f"{table} 标的与日期主键重复")
    for field in fields:
        if schema[field] == "REAL":
            values = pd.to_numeric(normalized[field], errors="raise").astype(float)
            if values.isin((float("inf"), float("-inf"))).any():
                raise ValueError(f"{table}.{field} 包含非有限数值")
            normalized[field] = values
    return normalized


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


def _with_prefix(code: object) -> str:
    """裸 6 位 → 带市场前缀；已带前缀的原样返回。

    全库统一口径：`92xxxx / 8xxxxx / 4xxxxx` → `bj`，
    `6xxxxx / 5xxxxx`（含 ETF）→ `sh`，其余（`0/1/3` 开头）→ `sz`。
    """
    c = str(code).strip()
    if c[:2] in ("sh", "sz", "bj"):
        return c
    if c.startswith(("92", "8", "4")):
        return "bj" + c
    if c.startswith(("6", "5")):
        return "sh" + c
    return "sz" + c


def _read_cached(table: str) -> pd.DataFrame:
    """读库里已有的表（没有/读失败就返回空表）。"只补缺的"各源共用。

    返回 **long** 时是 `(code,date,…)` 的 DataFrame（`date` 是列），
    `multi` 时是 `index=date` 的 DataFrame——`_existing_keys` 两种都能吃。
    """
    try:
        from datahub.core.read import read, tables
        if table not in tables():
            return pd.DataFrame()
        df = read(table)
        return df if isinstance(df, pd.DataFrame) else pd.DataFrame()
    except Exception:  # noqa: BLE001
        return pd.DataFrame()


def _existing_keys(table: str, key_of: Callable[[Any], Any]) -> set:
    """库里这张表**已经有哪些 key**（"只补缺的"缓存逻辑，各源共用）。

    `key_of` 把一行的日期转成 key（例如日期字符串）。
    long / multi 两种表都处理；表不存在或读失败就当没有。
    """
    df = _read_cached(table)
    if df.empty:
        return set()
    dates = df["date"] if "date" in df.columns else df.index
    return {key_of(x) for x in dates}


def _max_date(table: str) -> str | None:
    """库里这张表的最大日期，**只查 MAX、不把表读进内存**。

    `stock_daily` 有上千万行，`_read_cached` 那种整表读法在这里要吃掉几百 MB。
    """
    from datahub.core.conn import connect

    try:
        con = connect()
        try:
            row = con.execute(f'SELECT MAX(date) FROM "{table}"').fetchone()
        finally:
            con.close()
        return str(row[0]) if row and row[0] else None
    except Exception:  # noqa: BLE001
        return None
