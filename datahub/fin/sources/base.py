"""数据源的基础件：`Source` 契约 + 跨源共享的小工具。

为什么单独一层：`Source` 被几个取数模块引用，放 `__init__` 会绕成循环 import；
`_clip` / `_num` / `_with_prefix` / `_existing_keys` 是各源共用的清洗，也只该有一份。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

import pandas as pd


@dataclass(frozen=True)
class Source:
    table: str
    func: Callable
    params: dict = field(default_factory=dict)
    kind: str = "auto"        # auto / manual
    shape: str = "auto"       # auto / long / static（决定写库方式）
    enabled: bool = True      # False = 日常更新跳过（**手动节奏**，仍要检查新鲜度）
    frozen: bool = False      # True = **有意停更**（上游没了）；check / freshness 都不报它
    #: 事件型源的**抓取间隔（天）**：没有"当期"概念的表只能按时间节流。
    #: 只对 `freq=SPARSE/EVENT` 生效；周期表（D/M/Q/Y）**不要**设这个字段——
    #: 它们按"当期是否已覆盖"判断，不看间隔。
    min_interval_days: int | None = None
    #: 源能否**明确确认"没有新增"**：为 True 时，返回空表记 `无新增`（进 `report.unchanged`
    #: 并推进 `sync_log`）；否则记 `跳过`、**不推进**（下次还会试）。
    #: 只给"语义上可确认为无新数据"的源开（如事件表），盘中/未收盘类的源**不要**开。
    declares_unchanged: bool = False
    note: str = ""


def _clip(s: pd.Series, start: str, end: str) -> pd.Series:
    s = s.dropna()
    return s.loc[(s.index >= pd.Timestamp(start)) & (s.index <= pd.Timestamp(end))]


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
        import datahub.fin as fin
        if table not in fin.tables():
            return pd.DataFrame()
        df = fin.read(table)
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
