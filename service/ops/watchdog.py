"""Operational age display; this does not decide data-source completeness."""
from __future__ import annotations

from calendar import monthrange
from datetime import datetime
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
    yi, mi = divmod(local.year * 12 + local.month - 1 - BACKFILL_MONTHS, 12)
    month = mi + 1
    cutoff = local.replace(year=yi, month=month, day=min(local.day, monthrange(yi, month)[1]))
    return round(hours, 1), hours > 24, start < cutoff
