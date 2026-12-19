"""xaus API 来源。"""

from __future__ import annotations

import pandas as pd

from datahub.sources.base import _clip, history_start
from datahub.sources.base import series_dataset
from datahub.registration import SyncPlan, provider_source

from datahub.sources.feeds._http import _get

def xaus_gold(start: str, end: str, table: str = "", **_) -> pd.Series:
    """XAUS Gold Data API：伦敦金日频收盘（USD/oz），约 5 年历史，无需 key。"""
    if table:
        start = history_start(start, end, (table,), days=14, cold_start="2000-01-01")
    import requests

    r = _get("https://xaus.com/api/v1/history", timeout=30)
    pts = r.json().get("points") or []
    if not pts:
        raise RuntimeError("xaus 返回空 points")
    s = pd.Series({pd.Timestamp(p["d"]): float(p["c"]) for p in pts}).sort_index()
    return _clip(s, start, end)


DECLARATIONS = (
    provider_source('xau_usd', ('xau_usd',), xaus_gold,
                    dataset=series_dataset('xau_usd')),
)

PLANS = (
    SyncPlan('xau_usd', 'series', note='XAUS Gold API；2021-11 之前保留旧值', gap_policy="periods"),
)
