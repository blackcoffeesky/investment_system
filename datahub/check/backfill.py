"""Read-only plans for sources that publish predictable, backfillable periods."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import time, timedelta
from pathlib import Path

import pandas as pd

from datahub.check.coverage import _as_now
from datahub.core.conn import connection
from datahub.core.metadata_maintenance import FREQ_HINT
from datahub.registration import Registry
from shared.utils.trading_calendar import trading_days


@dataclass(frozen=True)
class SourceGaps:
    # A missing business period is not equivalent to an arbitrary calendar day.
    dates: tuple[str, ...] = ()
    missing: tuple[tuple[str, str], ...] = ()
    unknown: str = ""
    partial: str = ""
    today_snapshot: str = ""

    @property
    def window(self) -> tuple[str, str] | None:
        return (self.dates[0], self.dates[-1]) if self.dates else None


@dataclass(frozen=True)
class GapPlan:
    start: str
    end: str
    sources: dict[str, SourceGaps]

    def summary(self) -> str:
        details = []
        for name, part in self.sources.items():
            if part.unknown:
                details.append(f"{name} 未能确认：{part.unknown}")
            elif part.window:
                first, last = part.window
                details.append(f"{name} 缺 {len(part.missing)} 个表期（{first} 至 {last}）")
            if part.partial:
                details.append(f"{name}：{part.partial}")
        return f"{self.start} 至 {self.end}：" + ("；".join(details) or "已配置的回补源无已知缺口")


def _exists(con: sqlite3.Connection, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _periods(freq: str, market: str, lag: int, low: str, now: pd.Timestamp) -> list[tuple[str, str]]:
    # Lag is in calendar days at the market, not a number of sessions.
    us = market in {"US", "NYSE", "NASDAQ"}
    local = now.tz_convert("America/New_York") if us else now
    released = local - pd.Timedelta(days=lag)
    if freq == "D":
        day = released.date()
        if market != "NONE" and released.time() < (time(16) if us else time(15, 30)):
            day -= timedelta(days=1)
        hi = min(now.date(), day).isoformat()
        days = (pd.date_range(low, hi, freq="D") if market == "NONE" else
                trading_days(low, hi, market=market, strict=True)) if low <= hi else []
        return [(d.date().isoformat(), d.date().isoformat()) for d in days]
    if freq not in {"W", "M", "Q", "Y"}:
        raise ValueError(f"未声明 {freq} 的可靠可用期")
    edge = released.tz_localize(None).to_period(freq) - 1
    periods = pd.period_range(pd.Timestamp(low).to_period(freq), edge, freq=freq)
    # Do not fetch a partly included first period: monthly data may be stamped at its start.
    return [(p.start_time.date().isoformat(), p.end_time.date().isoformat())
            for p in periods if p.start_time.date().isoformat() >= low]


def plan_unresolved(registry: Registry, reason: str, *, end: str) -> GapPlan:
    """Keep failed preflight distinct from a clean source; do not use legacy starts."""
    return GapPlan(end, end, {s.id: SourceGaps(unknown=reason)
                             for s, _, p in registry.scheduled_sources()
                             if p.enabled and p.gap_policy})


def remaining(con: sqlite3.Connection, planned: SourceGaps) -> tuple[tuple[str, str], ...]:
    outstanding = []
    for table, day in planned.missing:
        # Low-frequency schemes write an observation at any date within the period.
        meta = con.execute("SELECT freq FROM metadata WHERE name=?", (table,)).fetchone()
        freq = FREQ_HINT[table][0] if table in FREQ_HINT else str(meta[0] or "D") if meta else "D"
        lo = (pd.Timestamp(day).to_period(freq).start_time.date().isoformat()
              if freq in {"W", "M", "Q", "Y"} else day)
        outstanding.extend(_missing(con, table, [(lo, day)]))
    return tuple(outstanding)


def _missing(con: sqlite3.Connection, table: str,
             periods: list[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    exists = _exists(con, table)
    # Registered table names are owned by DataHub. Double the delimiter as a second guard.
    ident = '"' + table.replace('"', '""') + '"'
    return tuple((table, hi) for lo, hi in periods if not exists or con.execute(
        f"SELECT 1 FROM {ident} WHERE date >= ? AND date <= ? LIMIT 1", (lo, hi)
    ).fetchone() is None)


def plan(path: Path, registry: Registry, *, end: str | None = None, months: int = 3) -> GapPlan:
    """No sync cursor, network IO, DDL, or writes. Source-owned schedules are absent."""
    if months < 1:
        raise ValueError("历史回补至少一个自然月")
    now = _as_now().tz_convert("Asia/Shanghai")
    live_day = str(now.date())
    if end is not None:
        bound = pd.Timestamp(end, tz="Asia/Shanghai") + pd.Timedelta(days=1, nanoseconds=-1)
        now = min(now, bound)
    low = str((now - pd.DateOffset(months=months)).date())
    high = str(now.date())
    results: dict[str, SourceGaps] = {}
    configured = [(src, dataset, schedule) for src, dataset, schedule in registry.scheduled_sources()
                  if schedule.enabled and not schedule.frozen and schedule.gap_policy]
    if not configured:
        return GapPlan(low, high, results)
    if not path.is_file():
        return GapPlan(low, high, {src.id: SourceGaps(unknown="业务库尚未初始化，请先显式初始化")
                                   for src, _, _ in configured})
    try:
        with connection(path, timeout=5.0, readonly=True) as con:
            meta = ({str(r[0]): (str(r[1] or "D"), str(r[2] or "CN"), int(r[3] or 0))
                     for r in con.execute("SELECT name,freq,market,lag_days FROM metadata")}
                    if _exists(con, "metadata") else {})
            for source, dataset, schedule in configured:
                try:
                    missing: list[tuple[str, str]] = []
                    starts: list[str] = []
                    for table in dataset.tables:
                        contract = FREQ_HINT.get(table) or meta.get(table)
                        if contract is None:
                            raise ValueError(f"{table} 缺少频率、市场和发布滞后登记")
                        freq, market, lag = contract
                        periods = _periods(freq, market, lag, low, now)
                        if not periods:
                            continue
                        absent = _missing(con, table, periods)
                        starts.extend(lo for lo, hi in periods if (table, hi) in absent)
                        missing.extend(absent)
                    dates = tuple(sorted({day for _, day in missing}))
                    if starts and dates and min(starts) < dates[0]:
                        dates = (min(starts), *dates)
                    result = SourceGaps(dates=dates, missing=tuple(missing))
                    if schedule.gap_policy == "stock_daily":
                        # Company lacks authoritative historical trading membership and
                        # suspension status: one present row is not proof of full cross-section.
                        result = SourceGaps(dates, tuple(missing),
                            partial="已存在交易日的逐股完整性未确认（缺少历史上市/停牌名单）",
                            today_snapshot=high if high == live_day and ("stock_daily", high) in missing else "")
                    results[source.id] = result
                except Exception as exc:  # Calendar failures make coverage unknown, not complete.
                    results[source.id] = SourceGaps(unknown=f"{type(exc).__name__}: {exc}")
    except sqlite3.Error as exc:
        results = {src.id: SourceGaps(unknown=f"{type(exc).__name__}: {exc}") for src, _, _ in configured}
    return GapPlan(low, high, results)
