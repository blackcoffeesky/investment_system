"""WGC 持仓数据集的校验和写入规则。"""

from functools import partial

import numpy as np
import pandas as pd

from datahub.core.write import single_value_differences, write_holdings
from datahub.parsers import wgc_etf, wgc_holdings
from datahub.registration import BUSINESS_TARGET, Dataset, IntakeOptions


HOLDINGS_TABLE = "cb_holdings"
HOLDINGS_FREQ = "Q"
HOLDINGS_NOTE = "WGC 季报：87 国篮子合计持仓（吨）；增持=差分"
HOLDINGS_LABEL = "WGC 央行黄金储备（季报）"


def _validate_holdings(content: pd.Series) -> pd.DataFrame:
    if not isinstance(content, pd.Series) or content.empty:
        raise ValueError("需要非空季度持仓序列")
    dates = pd.DatetimeIndex(content.index)
    if not dates.is_quarter_end.all() or dates.has_duplicates or dates.tz is not None:
        raise ValueError("日期必须为不重复的季度末")
    values = pd.to_numeric(content, errors="raise").to_numpy(dtype=float)
    return pd.DataFrame({"date": dates.astype("datetime64[ns]"), "value": values}).sort_values(
        "date", ignore_index=True)


HOLDINGS_DATASET = Dataset(
    HOLDINGS_TABLE, (BUSINESS_TARGET,), (HOLDINGS_TABLE,), _validate_holdings, single_value_differences,
    partial(write_holdings, table=HOLDINGS_TABLE, freq=HOLDINGS_FREQ, note=HOLDINGS_NOTE),
    inputs=("raw",), intake=IntakeOptions(("raw",), HOLDINGS_LABEL, HOLDINGS_NOTE, ("wgc",)),
)

ETF_TABLE = "gold_etf_holdings"
ETF_FREQ = "M"
ETF_NOTE = "WGC ETF 月报：全球黄金 ETF 持仓（吨）；净流入=差分"
ETF_LABEL = "WGC 全球黄金 ETF 持仓（月报）"


def _validate_etf(content: pd.Series | pd.DataFrame) -> pd.DataFrame:
    if isinstance(content, pd.Series):
        content = content.rename("value").rename_axis("date").reset_index()
    if not isinstance(content, pd.DataFrame) or list(content) != ["date", "value"] or content.empty:
        raise ValueError("需要非空 date,value 数据")
    dates = pd.to_datetime(content["date"], format="%Y-%m-%d", errors="raise")
    if (dates.isna().any() or dates.dt.tz is not None or not dates.dt.is_month_end.all()
            or not dates.eq(dates.dt.normalize()).all() or dates.duplicated().any()):
        raise ValueError("日期必须为不重复的月末日")
    values = pd.to_numeric(content["value"], errors="raise").astype(float)
    if not np.isfinite(values).all() or (values < 0).any():
        raise ValueError("持仓值必须为有限非负数")
    return pd.DataFrame({"date": dates.astype("datetime64[ns]"), "value": values}).sort_values(
        "date", ignore_index=True)


ETF_DATASET = Dataset(
    ETF_TABLE, (BUSINESS_TARGET,), (ETF_TABLE,), _validate_etf, single_value_differences,
    partial(write_holdings, table=ETF_TABLE, freq=ETF_FREQ, note=ETF_NOTE),
    inputs=("raw", "standard"), intake=IntakeOptions(("raw", "standard"), ETF_LABEL, ETF_NOTE, ("wgc_etf",)),
)
DATASETS = (HOLDINGS_DATASET, ETF_DATASET)
PARSERS = (wgc_holdings.declaration(HOLDINGS_DATASET.id), wgc_etf.declaration(ETF_DATASET.id))
