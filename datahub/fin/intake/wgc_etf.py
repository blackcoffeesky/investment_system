"""WGC 全球黄金 ETF 月报的数据集、文件源与解析器声明。"""

from __future__ import annotations

from pathlib import Path
import sqlite3

import numpy as np
import pandas as pd

from datahub.core.schema import DATA_SCHEMA_STATEMENTS
from datahub.parsers.wgc_etf import declaration
from datahub.fin.intake.single import single_value_differences
from datahub.fin.metadata_maintenance import ensure_metadata, refresh_metadata
from datahub.fin.write import write_multi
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


def _write(con: sqlite3.Connection, changes: dict[str, pd.DataFrame]) -> dict[str, int]:
    rows = changes[TABLE]
    for statement in DATA_SCHEMA_STATEMENTS:
        con.execute(statement)
    series = rows.set_index("date")["value"]
    count = write_multi(con, TABLE, series, rows["date"].max().date().isoformat())
    con.execute(
        "INSERT OR IGNORE INTO metadata(name, display, freq, unit, start_date, end_date,"
        " n_rows, note, kind, columns, market, lag_days) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (TABLE, TABLE, FREQ, "吨", "", "", 0, NOTE, "single", "", "NONE", 45),
    )
    con.execute("UPDATE metadata SET freq=?, note=? WHERE name=?", (FREQ, NOTE, TABLE))
    ensure_metadata(con, commit=False)
    refresh_metadata(con, commit=False)
    return {TABLE: count}


def _fetch_file(path: str | Path) -> bytes:
    return Path(path).read_bytes()


DATASET = Dataset(TABLE, (BUSINESS_TARGET,), (TABLE,), _validate, single_value_differences,
                  _write, inputs=("raw", "standard"))
PARSER = declaration(DATASET.id)
SOURCE = Source(KEY, DATASET.id, "file", "raw", _fetch_file, PARSER.id)
