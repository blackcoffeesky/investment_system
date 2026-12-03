"""WGC 黄金 ETF 月报解析 → 全球黄金 ETF **持仓量**（吨，月末）。

输入：WGC 的 `ETF_Flows_*.xlsx`，工作表 `Fund flows by month`。
结构：第 6 行是表头（Date / Gold US$/oz / Ounces / Tonnes / Value），
前 5 列是**全部基金合计**，右侧各列是单只基金。

为什么存持仓而不是流入
----------------------
WGC 这张表给的是**持仓水平**，"净流入"是它的一阶差分。和央行持仓一样：
只存水平，流量由消费层 diff 得到——避免同一件事存两份、还容易对不上。
"""

from __future__ import annotations

from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from datahub.registration import BUSINESS_TARGET, Dataset, FileImport, Parser, Source
from datahub.core.write import single_value_differences, write_holdings

SHEET = "Fund flows by month"
HEADER_ROW = 5          # 0-based，第 6 行
AGG_COLS = 5            # 前 5 列是合计：Date/Gold/Ounces/Tonnes/Value


def parse(path: str | Path) -> pd.Series:
    """→ Series（index=月末，值=全球黄金 ETF 持仓，吨）。"""
    p = Path(path)
    try:
        d = pd.read_excel(p, sheet_name=SHEET, header=HEADER_ROW)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(
            f"读不了 {p.name} 的 '{SHEET}' 工作表：{e}\n"
            "WGC 可能改了工作表名或表头位置，请更新 parsers/wgc_etf.py。") from e

    if d.shape[1] < 4:
        raise RuntimeError(f"{p.name} 的 '{SHEET}' 列数异常：{d.shape[1]}")

    # 前 5 列固定是合计列；列名可能带空格/换行，用位置取
    agg = d.iloc[:, :AGG_COLS].copy()
    agg.columns = ["date", "gold", "ounces", "tonnes", "value"]

    agg["date"] = pd.to_datetime(agg["date"], errors="coerce")
    agg = agg.dropna(subset=["date"]).set_index("date").sort_index()
    tonnes = pd.to_numeric(agg["tonnes"], errors="coerce").dropna()

    if tonnes.empty:
        raise RuntimeError(f"{p.name} 的 Tonnes 列解析为空，列结构可能变了。")

    tonnes.index = tonnes.index + pd.offsets.MonthEnd(0)
    tonnes = tonnes[~tonnes.index.duplicated(keep="last")].sort_index()
    tonnes.name = "gold_etf_holdings"
    return tonnes


def _parse_registered(content: bytes | str | Path) -> pd.Series:
    if isinstance(content, bytes):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "wgc.xlsx"
            path.write_bytes(content)
            return parse(path)
    return parse(content)


def declaration(dataset_id: str) -> Parser:
    return Parser("wgc_etf_xlsx", ("xlsx",), dataset_id, _parse_registered)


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
SOURCE = Source(KEY, DATASET.id, "file", "raw", _fetch_file, PARSER.id,
                file_import=FileImport(LABEL, FREQ, NOTE))
