"""WGC 央行黄金储备季报解析。

输入：WGC 的 `Data` 表（一行一个国家，一列一个季度，单位吨），
输出：**篮子国家合计**的季度持仓序列，date = 季末最后一天。

为什么要篮子
------------
WGC 覆盖 123 个国家，但只有 87 国是固定篮子（见 `cb_basket.txt`）。
不固定篮子的话，某个国家新纳入统计会造成"持仓跳增"的假信号。

修订
----
WGC 会回溯修订最近两个季度（`AWAITED` 表示尚未收到）。
所以每次都重算全表：数据库按 date upsert，天然覆盖修订值。
缺失季度按**上一季度**补（AWAITED 当持平处理）。
"""

from __future__ import annotations

from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd
from datahub.registration import BUSINESS_TARGET, Dataset, FileImport, Parser, Source
from datahub.core.write import single_value_differences, write_holdings

BASKET_FILE = Path(__file__).parent / "cb_basket.txt"


def _basket() -> list[str]:
    return [l.strip() for l in BASKET_FILE.read_text(encoding="utf-8").splitlines() if l.strip()]


def _quarter_end(label: str) -> pd.Timestamp:
    """'Q2 26' → 2026-06-30"""
    q, yy = label.upper().split()
    qn = int(q[1:])
    year = 2000 + int(yy)
    month = qn * 3
    return pd.Timestamp(year=year, month=month, day=1) + pd.offsets.MonthEnd(0)


def parse(path: str | Path) -> pd.Series:
    """→ Series（index=季末，值=篮子国家持仓合计，吨）。"""
    p = Path(path)
    try:
        raw = pd.read_excel(p, sheet_name="Data", header=0)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(
            f"读不了 {p.name}：{e}\n"
            "raw 结构可能变了（WGC 改过表名/表头）。请检查是否还有 'Data' 工作表、"
            "第一列是否仍是 Country。") from e

    if "Country" not in raw.columns:
        raise RuntimeError(
            f"{p.name} 的 Data 表里没有 'Country' 列，实际列：{list(raw.columns)[:6]}…\n"
            "WGC 可能改了表结构，请更新 parsers/wgc_holdings.py。")

    basket = _basket()
    missing = [b for b in basket if b not in set(raw["Country"].astype(str))]
    if missing:
        raise RuntimeError(
            f"篮子里有 {len(missing)} 个国家在表中找不到：{missing[:5]}…\n"
            "可能是国家改名或从统计中移除，请更新 cb_basket.txt。")

    qcols = [c for c in raw.columns if str(c).upper().startswith("Q") and len(str(c)) <= 6]
    if not qcols:
        raise RuntimeError(
            f"{p.name} 里找不到形如 'Q1 26' 的季度列。"
            "WGC 可能改了列名格式，请更新 parser。")

    sub = raw[raw["Country"].astype(str).isin(basket)].set_index("Country")[qcols]
    num = sub.apply(pd.to_numeric, errors="coerce")
    # AWAITED / 空 → 按上季度补（持仓不变），第一列缺失才留空
    num = num.ffill(axis=1)

    total = num.sum(axis=0, min_count=1).dropna()
    total.index = [_quarter_end(c) for c in total.index]
    total = total.sort_index()
    total.name = "cb_holdings"
    return total


def _parse_registered(content: bytes | str | Path) -> pd.Series:
    if isinstance(content, bytes):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "wgc_holdings.xlsx"
            path.write_bytes(content)
            return parse(path)
    return parse(content)


def declaration(dataset_id: str) -> Parser:
    return Parser("wgc_holdings_xlsx", ("xlsx", "xls"), dataset_id, _parse_registered)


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
SOURCE = Source(KEY, DATASET.id, "file", "raw", _fetch_file, PARSER.id,
                file_import=FileImport(LABEL, FREQ, NOTE))
