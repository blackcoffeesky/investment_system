"""抓取前的源到期判定与写入后的实际覆盖核对。"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

import pandas as pd

if TYPE_CHECKING:
    from datahub.fin.sources.base import Source


def _period_end(freq: str, today: pd.Timestamp, lag: int) -> pd.Timestamp | None:
    """按频率与公布滞后，算出"现在应该已经有的最新一期"是哪天。"""
    t = today - pd.Timedelta(days=max(int(lag), 0))
    f = str(freq or "D").upper()
    if f == "D":
        return t.normalize()
    if f == "W":
        return (t - pd.Timedelta(days=t.weekday() + 1)).normalize()
    if f == "M":
        return (t.replace(day=1) - pd.Timedelta(days=1)).normalize()
    if f == "Q":
        q_start = t.replace(month=((t.month - 1) // 3) * 3 + 1, day=1)
        return (q_start - pd.Timedelta(days=1)).normalize()
    if f == "Y":
        return pd.Timestamp(year=t.year - 1, month=12, day=31)
    return None


def _last_synced(con: sqlite3.Connection, table: str) -> pd.Timestamp | None:
    try:
        row = con.execute("SELECT last_at FROM sync_log WHERE name=?", (table,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return pd.Timestamp(row[0]) if row and row[0] else None


def _period_of(day: object, freq: str) -> pd.Period | None:
    """日期 → **所属观测期**（`M`→月、`Q`→季、`Y`→年；`D`→当日）。

    为什么不能直接比日期：`cn_money` 写的 `m1_*` 用**月初标签**（`2026-10-01` 代表 10 月），
    而"应到"是期末（`2026-10-31`）。直接比大小会把"已有 10 月数据"判成未覆盖 → 反复抓。
    比较**所属期**，月初 / 月末标签同属一期。
    """
    if day is None or str(day).strip() == "":
        return None
    ts = pd.Timestamp(str(day)[:10])
    rule = {"M": "M", "Q": "Q", "Y": "Y", "W": "W"}.get(freq.upper())
    return ts.to_period(rule) if rule else pd.Period(ts, freq="D")


def _source_due(con: sqlite3.Connection, s: "Source", tables: list[str],
                today: pd.Timestamp, *, force: bool = False,
                sparse_days: int = 30) -> tuple[bool, list[str], str]:
    """**这个源**现在该不该调：任一张表"应到而未到" → 调一次。

    返回 `(due, triggered_by, why)`：

    - `triggered_by` 列出需要抓取的表。由事件间隔触发时可以为空。
    - `why` 记录已覆盖的日期或事件间隔，包括间隔已到期的情形。
    """
    if force:
        return True, list(tables), "force"

    triggered: list[str] = []
    covered: list[tuple[str, object, object]] = []
    oldest_sparse: pd.Timestamp | None = None
    sparse_days_eff = int(s.min_interval_days or sparse_days)

    for t in tables:
        row = con.execute("SELECT freq, lag_days, end_date FROM metadata WHERE name=?",
                          (t,)).fetchone()
        if row is None:                    # 还没元数据 = 首次
            triggered.append(t)
            continue
        freq = str(row[0] or "D").upper()
        lag, end = int(row[1] or 0), row[2]

        if freq == "D":
            triggered.append(t)
            continue
        if freq in ("SPARSE", "EVENT"):
            last = _last_synced(con, t)
            if last is None:
                triggered.append(t)
            elif oldest_sparse is None or last < oldest_sparse:
                oldest_sparse = last
            continue
        exp = _period_end(freq, today, lag)
        if exp is None:
            triggered.append(t)
            continue
        have, need = _period_of(end, freq), _period_of(exp, freq)
        if have is not None and need is not None and have >= need:
            covered.append((t, end, exp))
        else:
            triggered.append(t)

    if triggered:
        return True, triggered, ""
    if oldest_sparse is not None:          # 周期表均已覆盖，按最早的事件表同步时间判定
        age = (today - oldest_sparse.normalize()).days
        why = f"{age} 天前抓过（间隔 {sparse_days_eff} 天）"
        return (age >= sparse_days_eff), [], why
    if covered:
        t, end, exp = covered[0]
        return False, [], f"已覆盖 {t}={end}（应到 {exp.date()}）"
    return True, list(tables), ""


def _still_behind(con: sqlite3.Connection, tables: list[str],
                  today: pd.Timestamp) -> list[str]:
    """调用之后**仍落后**的表（列全空 / 最新有效值停在旧期）。

    用来如实报"调用了但没补齐"：只报落后的表名，不拿总行数冒充每表成果。
    """
    behind: list[str] = []
    for t in tables:
        row = con.execute("SELECT freq, lag_days FROM metadata WHERE name=?", (t,)).fetchone()
        if row is None:
            behind.append(t)
            continue
        freq = str(row[0] or "D").upper()
        if freq in ("D", "SPARSE", "EVENT"):
            continue                      # 这两类不按"当期"判
        exp = _period_end(freq, today, int(row[1] or 0))
        if exp is None:
            continue
        # **用表里实际的最新日期**：metadata 的 end_date 要等本轮收尾才刷新，
        # 拿它判"是否补齐"会把刚写进去的数据当成没写。
        try:
            latest = con.execute(f'SELECT MAX(date) FROM "{t}"').fetchone()[0]
        except sqlite3.OperationalError:
            latest = None
        have, need = _period_of(latest, freq), _period_of(exp, freq)
        if have is None or (need is not None and have < need):
            behind.append(t)
    return behind
