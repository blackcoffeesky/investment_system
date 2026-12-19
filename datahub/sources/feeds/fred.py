"""FRED API 来源及 VIX 导入契约。"""

from __future__ import annotations

import pandas as pd

from datahub.sources.base import _clip, dated_series, history_start

from functools import partial
import sqlite3

from datahub.core.schema import DATA_SCHEMA_STATEMENTS
from datahub.core.write import single_value_differences, write_dated_series
from datahub.core.write import write_multi
from datahub.sources.base import series_dataset
from datahub.registration import BUSINESS_TARGET, Dataset, IntakeOptions, SyncPlan, provider_source

VIX_TABLE = "vix"
VIX_NOTE = "FRED"

def fred(series_id: str, start: str, end: str, table: str = "", **_) -> pd.Series:
    """FRED 单序列。走代理（国内直连不稳）。"""
    import os

    import pandas_datareader.data as web

    os.environ.setdefault("HTTP_PROXY", "http://127.0.0.1:7890")
    os.environ.setdefault("HTTPS_PROXY", "http://127.0.0.1:7890")
    if table:
        start = history_start(start, end, (table,), days=14)
    df = web.DataReader(series_id, "fred", start=start, end=end)
    return _clip(df[series_id].astype(float), start, end)


def us_cpi_surprise(start: str, end: str, table: str = "", **_) -> pd.Series:
    """美国 CPI 意外指数 = 同比 − AR(1) 预期（pp）。

    做法（标准、可复现）：
    1. FRED `CPIAUCSL` 取水平值
    2. 算同比（%）
    3. 对同比做**扩展窗口 AR(1)**：用 t 期之前的所有样本拟合 y_t = a·y_{t-1} + b，
       预测 t 期；不未来数据
    4. 意外 = 实际同比 − 预测

    正值 = 通胀高于自身惯性所隐含的水平。
    """
    import numpy as np

    if table:
        start = history_start(start, end, (table,), days=120)
    # Use a stable expanding training history, independent of the daily request window.
    # The 12 months needed for YoY plus 24 regressors exceed the old 800-day window.
    hist_start = min("1990-01-01", str((pd.Timestamp(start) - pd.DateOffset(years=4)).date()))
    cpi = fred("CPIAUCSL", start=hist_start, end=end)
    yoy = (cpi / cpi.shift(12) - 1.0) * 100.0
    yoy.index = yoy.index + pd.offsets.MonthEnd(0)
    yoy = yoy.dropna().sort_index()

    pred = {}
    for i in range(24, len(yoy)):
        hist = yoy.iloc[:i]
        x, y = hist.shift(1).dropna(), hist.iloc[1:]
        n = min(len(x), len(y))
        a, b = np.polyfit(x.to_numpy()[:n], y.to_numpy()[:n], 1)
        pred[yoy.index[i]] = a * hist.iloc[-1] + b
    sur = (yoy.loc[list(pred)] - pd.Series(pred)).dropna()
    sur.name = "gold_cpi_surprise"
    return _clip(sur, start, end)


def _validate_vix(content: pd.Series | pd.DataFrame) -> pd.DataFrame:
    if isinstance(content, pd.Series):
        content = content.rename("value").rename_axis("date").reset_index()
    if not isinstance(content, pd.DataFrame) or list(content) != ["date", "value"]:
        raise ValueError("需要 date,value 数据")
    dates = pd.to_datetime(content["date"], format="%Y-%m-%d", errors="raise")
    if (dates.isna().any() or dates.dt.tz is not None or dates.duplicated().any()
            or not dates.eq(dates.dt.normalize()).all()):
        raise ValueError("日期必须为不重复的自然日")
    values = pd.to_numeric(content["value"], errors="raise").astype(float)
    if values.isin((float("inf"), float("-inf"))).any():
        raise ValueError("VIX 包含非有限值")
    return pd.DataFrame({"date": dates, "value": values}).dropna(subset=["value"]).reset_index(drop=True)


def _write_vix(con: sqlite3.Connection, table: str, rows: pd.DataFrame) -> int:
    if rows.empty:
        return 0
    return write_multi(con, table, rows.set_index("date")["value"], rows["date"].max().date().isoformat())


def _finish_vix(con: sqlite3.Connection, tables: tuple[str, ...]) -> None:
    from datahub.core.metadata_maintenance import ensure_metadata, refresh_metadata

    for statement in DATA_SCHEMA_STATEMENTS:
        con.execute(statement)
    ensure_metadata(con, commit=False)
    con.execute("UPDATE metadata SET note=? WHERE name=?", (VIX_NOTE, tables[0]))
    refresh_metadata(con, commit=False)


VIX_DATASET = Dataset(VIX_TABLE, (BUSINESS_TARGET,), (VIX_TABLE,), _validate_vix,
                  partial(single_value_differences, tolerance=0), inputs=("standard",),
                  intake=IntakeOptions(("standard",)), write_table=_write_vix, finish_intake=_finish_vix)


USDCNY_DATASET = Dataset(
    "usdcny", (BUSINESS_TARGET,), ("usdcny",), dated_series,
    inputs=("standard",), write_table=write_dated_series,
)


DECLARATIONS = (
    provider_source('vix', ('vix',), fred,
                    params={'series_id': 'VIXCLS'}, dataset=VIX_DATASET),
    provider_source('usdcny', ('usdcny',), fred,
                    params={'series_id': 'DEXCHUS'}, dataset=USDCNY_DATASET),
    provider_source('usd_index', ('usd_index',), fred,
                    params={'series_id': 'DTWEXBGS'}, dataset=series_dataset('usd_index')),
    provider_source('fed_rate', ('fed_rate',), fred,
                    params={'series_id': 'DFF'}, dataset=series_dataset('fed_rate')),
    provider_source('real_yield_10y', ('real_yield_10y',), fred,
                    params={'series_id': 'DFII10'}, dataset=series_dataset('real_yield_10y')),
    provider_source('geopolitic_risk', ('geopolitic_risk',), fred,
                    params={'series_id': 'GPRC'}, dataset=series_dataset('geopolitic_risk')),
    provider_source('gold_cpi_surprise', ('gold_cpi_surprise',), us_cpi_surprise,
                    dataset=series_dataset('gold_cpi_surprise')),
)

PLANS = (
    SyncPlan('vix', 'series', note=VIX_NOTE, gap_policy="periods"),
    SyncPlan('usdcny', 'series', note='FRED'),
    SyncPlan('usd_index', 'series', note='FRED 广义美元指数'),
    SyncPlan('fed_rate', 'series', note='FRED 联邦基金有效利率'),
    SyncPlan('real_yield_10y', 'series', note='FRED 10 年 TIPS'),
    SyncPlan('geopolitic_risk', 'series', enabled=False, frozen=True, note='FRED 无此序列；旧数据冻结，新数据改用 world_tension'),
    SyncPlan('gold_cpi_surprise', 'series', note='FRED CPIAUCSL → 同比 − AR(1) 预期', gap_policy="periods"),
)
