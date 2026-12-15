"""world_tension API 来源。"""

from __future__ import annotations

import pandas as pd

from datahub.sources.base import _clip, history_start
from datahub.sources.base import series_dataset
from datahub.registration import SyncPlan, provider_source

from datahub.sources.feeds._http import _get

def world_tension(start: str, end: str, index: str = "world_tension", table: str = "", **_) -> pd.Series:
    """World Tension Meter：地缘紧张指数（0–100）。CC BY 4.0，需注明出处。

    该站 2026-03-23 才建账本；单次最多 366 天，所以按年切段拉取。
    """
    if table:
        start = history_start(start, end, (table,), days=14, cold_start="2026-03-23")
    import requests

    frames = []
    cur = pd.Timestamp(start)
    stop = pd.Timestamp(end)
    while cur <= stop:
        seg_end = min(cur + pd.Timedelta(days=365), stop)
        r = _get("https://worldtensionmeter.com/api/v1/history",
                 params={"index": index, "from": str(cur.date()),
                         "to": str(seg_end.date()), "format": "json"}, timeout=30)
        pts = r.json().get("series") or []
        if pts:
            frames.append(pd.Series({pd.Timestamp(p["date"]): float(p["score"])
                                     for p in pts}))
        cur = seg_end + pd.Timedelta(days=1)
    if not frames:
        raise RuntimeError("wtm 没有返回任何数据")
    return _clip(pd.concat(frames).sort_index(), start, end)


DECLARATIONS = (
    provider_source('world_tension', ('world_tension',), world_tension,
                    dataset=series_dataset('world_tension')),
)

PLANS = (
    SyncPlan('world_tension', 'series', note='World Tension Meter（2026-03 起）'),
)
