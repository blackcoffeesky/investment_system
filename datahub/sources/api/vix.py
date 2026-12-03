"""FRED VIX：单值数据集和标准数据源。"""

from functools import partial
import sqlite3

import pandas as pd

from datahub.core.schema import DATA_SCHEMA_STATEMENTS
from datahub.fin.intake.single import single_value_differences
from datahub.fin.write import write_multi
from datahub.registration import BUSINESS_TARGET, Dataset, Source

TABLE = "vix"
NOTE = "FRED"


def fred(series_id: str, start: str, end: str, **kwargs) -> pd.Series:
    from datahub.fin.sources.other import fred as fetch_fred

    return fetch_fred(series_id=series_id, start=start, end=end, **kwargs)


def _validate(content: pd.Series | pd.DataFrame) -> pd.DataFrame:
    if isinstance(content, pd.Series):
        content = content.rename("value").rename_axis("date").reset_index()
    if not isinstance(content, pd.DataFrame) or list(content) != ["date", "value"]:
        raise ValueError("需要 date,value 数据")
    dates = pd.to_datetime(content["date"], format="%Y-%m-%d", errors="raise")
    if (dates.isna().any() or dates.dt.tz is not None or dates.duplicated().any()
            or not dates.eq(dates.dt.normalize()).all()):
        raise ValueError("日期必须为不重复的自然日")
    values = pd.to_numeric(content["value"], errors="raise").astype(float)
    return pd.DataFrame({"date": dates, "value": values}).dropna(subset=["value"]).reset_index(drop=True)


def _write(con: sqlite3.Connection, changes: dict[str, pd.DataFrame]) -> dict[str, int]:
    from datahub.fin.update import _ensure_meta, refresh_metadata

    rows = changes[TABLE]
    for statement in DATA_SCHEMA_STATEMENTS:
        con.execute(statement)
    values = rows.set_index("date")["value"]
    count = write_multi(con, TABLE, values, rows["date"].max().date().isoformat())
    _ensure_meta(con, commit=False)
    con.execute("UPDATE metadata SET note=? WHERE name=?", (NOTE, TABLE))
    refresh_metadata(con, commit=False)
    return {TABLE: count}


DATASET = Dataset(TABLE, (BUSINESS_TARGET,), (TABLE,), _validate,
                  partial(single_value_differences, tolerance=0), _write, inputs=("standard",))
SOURCE = Source(TABLE, DATASET.id, "api", "standard", fred, params={"series_id": "VIXCLS"})
