"""WGC 央行黄金储备的季度文件导入声明。"""

from functools import partial
from pathlib import Path

import pandas as pd

from datahub.imports.single import single_value_differences, write_holdings
from datahub.parsers.wgc_holdings import declaration
from datahub.registration import BUSINESS_TARGET, Dataset, Source

TABLE = "cb_holdings"
KEY = "wgc"
FREQ = "Q"
NOTE = "WGC 季报：87 国篮子合计持仓（吨）；增持=差分"
LABEL = "WGC 央行黄金储备（季报，xlsx）"


def _validate(content: pd.Series) -> pd.DataFrame:
    if not isinstance(content, pd.Series) or content.empty:
        raise ValueError("需要非空季度持仓序列")
    dates = pd.DatetimeIndex(content.index)
    if not dates.is_quarter_end.all() or dates.has_duplicates or dates.tz is not None:
        raise ValueError("日期必须为不重复的季度末")
    values = pd.to_numeric(content, errors="raise").to_numpy(dtype=float)
    return pd.DataFrame({"date": dates.astype("datetime64[ns]"), "value": values}).sort_values(
        "date", ignore_index=True)


def _fetch_file(path: str | Path) -> bytes:
    return Path(path).read_bytes()


DATASET = Dataset(TABLE, (BUSINESS_TARGET,), (TABLE,), _validate, single_value_differences,
                  partial(write_holdings, table=TABLE, freq=FREQ, note=NOTE), inputs=("raw",))
PARSER = declaration(DATASET.id)
SOURCE = Source(KEY, DATASET.id, "file", "raw", _fetch_file, PARSER.id)
