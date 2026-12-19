"""Read-only coverage facts for sources that publish predictable, backfillable periods."""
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
class SourceCoverage:
    missing: tuple[tuple[str, str, str], ...] = ()
    unknown: str = ""
    partial: str = ""
    kind: str = ""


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


def remaining(con: sqlite3.Connection, periods: tuple[tuple[str, str, str], ...]) -> tuple[tuple[str, str], ...]:
    return tuple(item for table, lo, hi in periods for item in _missing(con, table, [(lo, hi)]))


def _missing(con: sqlite3.Connection, table: str,
             periods: list[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    exists = _exists(con, table)
    # Registered table names are owned by DataHub. Double the delimiter as a second guard.
    ident = '"' + table.replace('"', '""') + '"'
    return tuple((table, hi) for lo, hi in periods if not exists or con.execute(
        f"SELECT 1 FROM {ident} WHERE date >= ? AND date <= ? LIMIT 1", (lo, hi)
    ).fetchone() is None)


def coverage(path: Path, registry: Registry, *, start: str, end: str) -> dict[str, SourceCoverage]:
    """Report observed gaps inside the caller's explicit interval, without execution policy."""
    now = _as_now().tz_convert("Asia/Shanghai")
    now = min(now, pd.Timestamp(end, tz="Asia/Shanghai") + pd.Timedelta(days=1, nanoseconds=-1))
    low = start
    results: dict[str, SourceCoverage] = {}
    configured = [(src, dataset, schedule) for src, dataset, schedule in registry.scheduled_sources()
                  if schedule.enabled and not schedule.frozen and schedule.coverage_kind]
    if not configured:
        return results
    if not path.is_file():
        return {src.id: SourceCoverage(unknown="业务库尚未初始化，请先显式初始化")
                                   for src, _, _ in configured}
    try:
        with connection(path, timeout=5.0, readonly=True) as con:
            meta = ({str(r[0]): (str(r[1] or "D"), str(r[2] or "CN"), int(r[3] or 0))
                     for r in con.execute("SELECT name,freq,market,lag_days FROM metadata")}
                    if _exists(con, "metadata") else {})
            for source, dataset, schedule in configured:
                try:
                    missing: list[tuple[str, str, str]] = []
                    for table in dataset.tables:
                        contract = FREQ_HINT.get(table) or meta.get(table)
                        if contract is None:
                            raise ValueError(f"{table}: no frequency/release metadata")
                        periods = _periods(*contract, low, now)
                        absent = set(_missing(con, table, periods))
                        missing.extend((table, lo, hi) for lo, hi in periods if (table, hi) in absent)
                    result = SourceCoverage(tuple(sorted(missing, key=lambda p: (p[1], p[0]))),
                                            kind=schedule.coverage_kind,
                                            partial="已存在交易日的逐股完整性未确认（缺少历史上市/停牌名单）" if schedule.coverage_kind == "stock_daily" else "")
                    results[source.id] = result
                except Exception as exc:  # Calendar failures make coverage unknown, not complete.
                    results[source.id] = SourceCoverage(unknown=f"{type(exc).__name__}: {exc}")
    except Exception as exc:  # Unreadable coverage metadata must not change execution policy.
        results = {src.id: SourceCoverage(unknown=f"{type(exc).__name__}: {exc}") for src, _, _ in configured}
    return results
