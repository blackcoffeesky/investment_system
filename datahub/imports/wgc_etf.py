"""WGC 全球黄金 ETF 月报的数据集、文件源与解析器声明。"""

from __future__ import annotations

from functools import partial
from pathlib import Path

import numpy as np
import pandas as pd

from datahub.parsers.wgc_etf import declaration
from datahub.imports.single import single_value_differences, write_holdings
from datahub.registration import BUSINESS_TARGET, Dataset, Source

TABLE = "gold_etf_holdings"
KEY = "wgc_etf"
FREQ = "M"
NOTE = "WGC ETF 月报：全球黄金 ETF 持仓（吨）；净流入=差分"
LABEL = "WGC 全球黄金 ETF 持仓（月报）"


def _validate(content: pd.Series | pd.DataFrame) -> pd.DataFrame:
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


def _fetch_file(path: str | Path) -> bytes:
    return Path(path).read_bytes()


DATASET = Dataset(TABLE, (BUSINESS_TARGET,), (TABLE,), _validate, single_value_differences,
                  partial(write_holdings, table=TABLE, freq=FREQ, note=NOTE), inputs=("raw", "standard"))
PARSER = declaration(DATASET.id)
SOURCE = Source(KEY, DATASET.id, "file", "raw", _fetch_file, PARSER.id)
