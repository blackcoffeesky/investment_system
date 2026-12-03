"""CLI 和 Web 可选文件源及表级更新提示。"""

from dataclasses import dataclass
from typing import Callable

from datahub.imports import wgc_etf, wgc_holdings


@dataclass(frozen=True)
class IntakeSource:
    key: str
    parser: Callable
    table: str
    freq: str
    note: str = ""
    inputs: tuple[str, ...] = ("raw",)
    label: str = ""


SOURCES = {
    module.KEY: IntakeSource(module.KEY, module.PARSER.parse, module.DATASET.tables[0],
                             module.FREQ, module.NOTE, module.DATASET.inputs, module.LABEL)
    for module in (wgc_holdings, wgc_etf)
}
TABLE_TO_KEY = {source.table: source.key for source in SOURCES.values()}


def hint_for(table: str) -> str | None:
    key = TABLE_TO_KEY.get(table)
    if key is None:
        return None
    return f"{SOURCES[key].note}；需手工导入：python -m datahub.fin.intake {key} <xlsx> --load"
