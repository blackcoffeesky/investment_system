"""数据集、输入源、解析器与目标库的装配。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import sqlite3
from typing import Any, Callable, Iterable, Mapping, TypeVar

import pandas as pd

from datahub import DB_PATH

BUSINESS_TARGET = "business"


@dataclass(frozen=True)
class Dataset:
    id: str
    targets: tuple[str, ...]
    tables: tuple[str, ...]
    validate: Callable[[Any], pd.DataFrame | dict[str, pd.DataFrame]] | None = None
    differences: Callable[[sqlite3.Connection | None, dict[str, pd.DataFrame]],
                          dict[str, pd.DataFrame]] | None = None
    write: Callable[[sqlite3.Connection, dict[str, pd.DataFrame]], dict[str, int]] | None = None
    inputs: tuple[str, ...] = ()


@dataclass(frozen=True)
class Schedule:
    result: str
    shape: str = "auto"
    enabled: bool = True
    frozen: bool = False
    min_interval_days: int | None = None
    declares_unchanged: bool = False
    note: str = ""
    backfill: str | None = None


@dataclass(frozen=True)
class Source:
    id: str
    dataset: str
    method: str
    output: str
    fetch: Callable[..., Any]
    parser_id: str | None = None
    params: Mapping[str, Any] = field(default_factory=dict)
    schedule: Schedule | None = None


def scheduled(source_id: str, tables: tuple[str, ...], fetch: Callable[..., Any],
              schedule: Schedule, *, params: Mapping[str, Any] | None = None,
              dataset: Dataset | None = None) -> tuple[Dataset, Source]:
    dataset = dataset if dataset is not None else Dataset(source_id, (BUSINESS_TARGET,), tables)
    return dataset, Source(source_id, dataset.id, "api", "standard", fetch,
                           params={} if params is None else params, schedule=schedule)


def api_declarations() -> tuple[tuple[Dataset, Source], ...]:
    from datahub.sources.api import akshare, ashare, cftc, fred, fuyao, world_tension, xaus

    return (fred.DECLARATIONS + akshare.DECLARATIONS + ashare.DECLARATIONS
            + fuyao.DECLARATIONS + cftc.DECLARATIONS + world_tension.DECLARATIONS
            + xaus.DECLARATIONS)


@dataclass(frozen=True)
class Parser:
    id: str
    formats: tuple[str, ...]
    dataset: str
    parse: Callable[[Any], Any]


@dataclass(frozen=True)
class Registry:
    datasets: Mapping[str, Dataset]
    sources: Mapping[str, Source]
    parsers: Mapping[str, Parser]
    targets: Mapping[str, Path]


_Declaration = TypeVar("_Declaration", Dataset, Source, Parser)


def _index(items: Iterable[_Declaration]) -> dict[str, _Declaration]:
    indexed: dict[str, _Declaration] = {}
    for item in items:
        if not item.id or item.id in indexed:
            raise ValueError(f"重复或空的注册 ID：{item.id!r}")
        indexed[item.id] = item
    return indexed


def load_registry(*, targets: Mapping[str, str | Path] | None = None,
                  datasets: Iterable[Dataset] | None = None,
                  sources: Iterable[Source] | None = None,
                  parsers: Iterable[Parser] | None = None) -> Registry:
    """装配并校验数据集、目标库、源与解析器之间的引用。"""
    from datahub.fin.intake.wgc_etf import DATASET, PARSER, SOURCE

    paths = {key: Path(path) for key, path in
             ({BUSINESS_TARGET: DB_PATH} if targets is None else targets).items()}
    declarations = api_declarations() if datasets is None or sources is None else ()
    ds = _index((DATASET, *(d for d, _ in declarations)) if datasets is None else datasets)
    src = _index((SOURCE, *(s for _, s in declarations)) if sources is None else sources)
    ps = _index((PARSER,) if parsers is None else parsers)
    for entry in ds.values():
        if not entry.targets or set(entry.targets) - paths.keys():
            raise ValueError(f"数据集 {entry.id} 引用了未知目标")
        handlers = (entry.validate, entry.differences, entry.write)
        if (set(entry.inputs) - {"raw", "standard"}
                or (entry.inputs and not all(callable(handler) for handler in handlers))
                or (not entry.inputs and any(handler is not None for handler in handlers))):
            raise ValueError(f"数据集 {entry.id} 的输入种类声明无效")
        if (not entry.tables or len(set(entry.tables)) != len(entry.tables)
                or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table) for table in entry.tables)):
            raise ValueError(f"数据集 {entry.id} 的目标表声明无效")
    for entry in ps.values():
        if entry.dataset not in ds or "raw" not in ds[entry.dataset].inputs or not entry.formats:
            raise ValueError(f"解析器 {entry.id} 的数据集或格式声明无效")
    for entry in src.values():
        if entry.dataset not in ds:
            raise ValueError(f"源 {entry.id} 引用了未知数据集")
        if (entry.output not in ds[entry.dataset].inputs
                and not (entry.schedule is not None and entry.output == "standard"
                         and not ds[entry.dataset].inputs)):
            raise ValueError(f"源 {entry.id} 输出了数据集不支持的输入种类：{entry.output}")
        parser = ps.get(entry.parser_id) if entry.parser_id is not None else None
        if entry.output == "raw" and parser is not None and parser.dataset == entry.dataset:
            continue
        if entry.output == "standard" and entry.parser_id is None:
            continue
        raise ValueError(f"源 {entry.id} 的输出种类或解析器声明无效")
    return Registry(ds, src, ps, paths)
