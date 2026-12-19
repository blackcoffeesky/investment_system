"""cftc API 来源。"""

from __future__ import annotations

import time

import pandas as pd

from datahub.sources.base import _clip, history_start
from datahub.sources.base import series_dataset
from datahub.registration import SyncPlan, provider_source

def cot_gold_net(start: str, end: str, timeout: int = 60, table: str = "", **_) -> pd.Series:
    """CFTC Legacy 持仓报告：黄金非商业**净多头占未平仓量（%）**，周频。

    数据来自 CFTC 的 Socrata 公开接口（无需 token，但无 token 时限流较严，
    失败会抛异常交给 update 记录）。源日期是**周二**（报告截止），
    这里对齐到当周周日，与旧口径一致。
    """
    if table:
        start = history_start(start, end, (table,), days=28, cold_start="2000-01-01")
    import os

    import requests

    os.environ.setdefault("HTTP_PROXY", "http://127.0.0.1:7890")
    os.environ.setdefault("HTTPS_PROXY", "http://127.0.0.1:7890")

    # 只取需要的区间 + 只要必要列，减少被限流的概率
    since = (pd.Timestamp(start) - pd.Timedelta(days=7)).strftime("%Y-%m-%d")
    params = {"$limit": 50000,
              "$select": "report_date_as_yyyy_mm_dd,contract_market_name,"
                         "pct_of_oi_noncomm_long_all,pct_of_oi_noncomm_short_all",
              "$where": f"contract_market_name like '%GOLD%' "
                        f"AND report_date_as_yyyy_mm_dd >= '{since}'",
              "$order": "report_date_as_yyyy_mm_dd"}
    token = os.environ.get("CFTC_APP_TOKEN")
    if token:
        params["$$app_token"] = token
    # 无 token 时 Socrata 会 403 限流，退避重试几次
    last = None
    for i in range(3):
        r = requests.get("https://publicreporting.cftc.gov/resource/6dca-aqww.json",
                         params=params, timeout=timeout)
        if r.status_code == 200:
            break
        last = r
        time.sleep(2 + 4 * i)
    if r.status_code != 200:
        raise RuntimeError(f"CFTC 接口 {r.status_code}（多半是限流，已重试 3 次）")
    r = r if last is None or r.status_code == 200 else r
    d = pd.DataFrame(r.json())
    if d.empty:
        raise RuntimeError("CFTC 返回空；接口可能改版或限流")

    names = sorted(d["contract_market_name"].dropna().unique())
    gold = d[d["contract_market_name"].str.fullmatch("GOLD", case=False, na=False)]
    if gold.empty:
        raise RuntimeError(f"CFTC 里找不到 'GOLD' 合约，现有：{names[:6]}")

    gold = (gold.drop_duplicates(subset=["report_date_as_yyyy_mm_dd"], keep="last")
                .assign(date=lambda x: pd.to_datetime(x["report_date_as_yyyy_mm_dd"]))
                .set_index("date").sort_index())
    net = (pd.to_numeric(gold["pct_of_oi_noncomm_long_all"], errors="coerce")
           - pd.to_numeric(gold["pct_of_oi_noncomm_short_all"], errors="coerce"))
    net = _weekly_gold(net, end)
    net.name = "gold_cot_net_long"
    return _clip(net, start, end)


def _weekly_gold(net: pd.Series, end: str, *, today: str | None = None) -> pd.Series:
    """Last valid observation per completed Sunday-labelled week."""
    current = pd.Timestamp(today) if today else pd.Timestamp.now(tz="Asia/Shanghai")
    last_sunday = current - pd.Timedelta(days=current.weekday() + 1)
    net = net.dropna().sort_index().loc[:end]
    net.index = net.index + pd.to_timedelta(6 - net.index.dayofweek, unit="D")
    cutoff = min(end, last_sunday.date().isoformat())
    return net.loc[~net.index.duplicated(keep="last")].loc[:cutoff]



DECLARATIONS = (
    provider_source('gold_cot_net_long', ('gold_cot_net_long',), cot_gold_net,
                    dataset=series_dataset('gold_cot_net_long')),
)

PLANS = (
    SyncPlan('gold_cot_net_long', 'series', note='CFTC Legacy：非商业净多头/未平仓量（%）', gap_policy="periods"),
)
