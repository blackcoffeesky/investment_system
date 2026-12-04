"""手工月度单值表的标准导入契约。"""

from functools import partial
from pathlib import Path

import numpy as np
import pandas as pd

from datahub.core.metadata_maintenance import ensure_metadata, refresh_metadata
from datahub.core.schema import DATA_SCHEMA_STATEMENTS
from datahub.core.write import single_value_differences, write_multi
from datahub.registration import BUSINESS_TARGET, Dataset, FileImport, Source


def _monthly_frame(content, *, allow_month_start):
    if not isinstance(content, pd.DataFrame) or set(content.columns) != {"date", "value"} or len(content.columns) != 2 or content.empty:
        raise ValueError("需要非空 date,value 数据")
    dates = pd.to_datetime(content["date"], format="%Y-%m-%d", errors="raise")
    valid = dates.dt.is_month_end
    if allow_month_start:
        valid = valid | dates.dt.is_month_start
    if not valid.all() or dates.dt.tz is not None or dates.duplicated().any() or not dates.eq(dates.dt.normalize()).all():
        raise ValueError("日期必须是允许的月度边界且不得重复")
    values = pd.to_numeric(content["value"], errors="raise").astype(float)
    if not np.isfinite(values).all():
        raise ValueError("value 必须是有限数值")
    return pd.DataFrame({"date": dates, "value": values}).sort_values("date", ignore_index=True)


def _validate_equity(content):
    return _monthly_frame(content, allow_month_start=True)


def _validate_insider(content):
    return _monthly_frame(content, allow_month_start=False)


def _write(con, changes, *, table, display, note):
    rows = changes[table]
    for statement in DATA_SCHEMA_STATEMENTS:
        con.execute(statement)
    count = write_multi(con, table, rows.set_index("date")["value"],
                        rows["date"].max().date().isoformat())
    con.execute(
        "INSERT OR IGNORE INTO metadata(name,display,freq,unit,note,kind,columns,market,lag_days)"
        " VALUES (?,?,'M','亿元',?,'single','','NONE',15)",
        (table, display, note),
    )
    ensure_metadata(con, commit=False)
    refresh_metadata(con, commit=False)
    return {table: count}


def _fetch_file(path):
    return Path(path).read_bytes()


def _declare(table, display, note, validate):
    dataset = Dataset(table, (BUSINESS_TARGET,), (table,), validate, single_value_differences,
                      partial(_write, table=table, display=display, note=f"手工维护；{note}"),
                      inputs=("standard",))
    source = Source(table, table, "file", "standard", _fetch_file,
                    file_import=FileImport(display, "M", note))
    return dataset, source


DECLARATIONS = (
    _declare("equity_fin_monthly", "股票融资月度增量", "人行社融表解析后导出", _validate_equity),
    _declare("insider_net", "内部人净增持", "内部人净增持", _validate_insider),
)
