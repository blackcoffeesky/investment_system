"""货币供应：一次获取四张月初单值表。"""

from functools import partial
import sqlite3

import numpy as np
import pandas as pd

from datahub.core.schema import DATA_SCHEMA_STATEMENTS
from datahub.fin.intake.single import single_value_differences
from datahub.fin.write import write_multi
from datahub.registration import BUSINESS_TARGET, Dataset, Source

TABLES = ("m1_yoy", "m2_yoy", "m1_level", "m2_level")
NOTE = "货币供应，一并取 4 张表"


def cn_money(start: str, end: str, **kwargs) -> pd.DataFrame:
    from datahub.fin.sources.akshare import cn_money as fetch_money

    return fetch_money(start=start, end=end, **kwargs)


def _validate(content: pd.DataFrame) -> dict[str, pd.DataFrame]:
    if not isinstance(content, pd.DataFrame):
        raise ValueError("货币供应输入须为 DataFrame")
    data = content.set_index("date") if "date" in content.columns else content
    if len(data.columns) != len(TABLES) or set(data.columns) != set(TABLES):
        raise ValueError(f"货币供应输入须包含列：{', '.join(TABLES)}")
    dates = pd.DatetimeIndex(pd.to_datetime(data.index, format="%Y-%m-%d", errors="raise"))
    if (dates.isna().any() or dates.tz is not None or dates.has_duplicates
            or not dates.is_month_start.all() or not (dates == dates.normalize()).all()):
        raise ValueError("货币供应日期必须为不重复的月初日")
    frames = {}
    for table in TABLES:
        values = pd.to_numeric(data[table], errors="raise").to_numpy(dtype=float)
        present = ~np.isnan(values)
        if not np.isfinite(values[present]).all():
            raise ValueError(f"{table} 包含非有限值")
        frames[table] = pd.DataFrame({"date": dates[present], "value": values[present]}).sort_values(
            "date", ignore_index=True)
    return frames


def _write(con: sqlite3.Connection, changes: dict[str, pd.DataFrame]) -> dict[str, int]:
    from datahub.fin.update import _ensure_meta, refresh_metadata

    for statement in DATA_SCHEMA_STATEMENTS:
        con.execute(statement)
    counts = {}
    for table, rows in changes.items():
        if not rows.empty:
            values = rows.set_index("date")["value"]
            counts[table] = write_multi(con, table, values, rows["date"].max().date().isoformat())
    _ensure_meta(con, commit=False)
    con.executemany("UPDATE metadata SET note=? WHERE name=?", ((NOTE, key) for key in counts))
    refresh_metadata(con, commit=False)
    return counts


DATASET = Dataset("cn_money", (BUSINESS_TARGET,), TABLES, _validate,
                  partial(single_value_differences, tolerance=0), _write, inputs=("standard",))
SOURCE = Source("cn_money", DATASET.id, "api", "standard", cn_money)
