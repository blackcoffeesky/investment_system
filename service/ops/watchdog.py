"""Operational age display; this does not decide data-source completeness."""
from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime
from zoneinfo import ZoneInfo


BACKFILL_MONTHS = 3
TIMEZONE = ZoneInfo("Asia/Shanghai")


def run_age(last: dict | None, *, now: datetime) -> tuple[float | None, bool, bool]:
    if not last or not last.get("started_at"):
        return None, False, False
    # Existing naive marks are written in the service host's time zone.
    start = datetime.fromisoformat(last["started_at"]).astimezone(TIMEZONE)
    local = now.astimezone(TIMEZONE)
    hours = (local - start).total_seconds() / 3600
    cutoff_day = history_start(local.date())
    cutoff = local.replace(year=cutoff_day.year, month=cutoff_day.month, day=cutoff_day.day)
    return round(hours, 1), hours > 24, start < cutoff


def history_start(day: date) -> date:
    yi, mi = divmod(day.year * 12 + day.month - 1 - BACKFILL_MONTHS, 12)
    month = mi + 1
    return day.replace(year=yi, month=month, day=min(day.day, monthrange(yi, month)[1]))
