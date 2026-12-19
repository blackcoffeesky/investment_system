"""数据集、输入源、解析器与目标库的装配。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import sqlite3
from typing import Any, Callable, Iterable, Literal, Mapping, TypeVar

import pandas as pd

from datahub import DB_PATH

BUSINESS_TARGET = "business"
WriteMode = Literal["preview", "commit", "daily", "backfill"]


@dataclass(frozen=True)
class IntakeOptions:
    inputs: tuple[str, ...]      # What types of inputs can be manually imported?（"raw" / "standard"）
    label: str = ""              # Display Name
    note: str = ""               # import tips
    aliases: tuple[str, ...] = () # CLI aliases

@dataclass(frozen=True)
class Dataset:
    id: str
    targets: tuple[str, ...]
    tables: tuple[str, ...]
    validate: Callable[[Any], pd.DataFrame | dict[str, pd.DataFrame]] | None = None
    differences: Callable[[sqlite3.Connection | None, dict[str, pd.DataFrame]],
                          dict[str, pd.DataFrame]] | None = None
    # Intake batch writer includes metadata maintenance and leaves commit to the caller.
    write: Callable[[sqlite3.Connection, dict[str, pd.DataFrame]], dict[str, int]] | None = None
    inputs: tuple[str, ...] = ()
    intake: IntakeOptions | None = None
    # Writes a single target on the caller's connection without committing.
    write_table: Callable[[sqlite3.Connection, str, pd.DataFrame], int] | None = None
    # Updates metadata for tables written through write_table in the intake transaction.
    finish_intake: Callable[[sqlite3.Connection, tuple[str, ...]], None] | None = None
    # A comparator may be used by intake, daily or backfill independently.
    difference_modes: tuple[WriteMode, ...] = ("preview", "commit")


@dataclass(frozen=True)
class SyncPlan:
    source_id: str
    result: str
    enabled: bool = True
    frozen: bool = False
    min_interval_days: int | None = None
    declares_unchanged: bool = False
    note: str = ""
    backfill: Callable[..., Any] | None = None
    freshness_from_sync: bool = False  # Current snapshot; change rows may be sparse.


@dataclass(frozen=True)
class FetchResult:
    data: Any
    warnings: tuple[str, ...]
    listing_preview: list[dict[str, str]] | None = None
    source_stats: dict[str, int | dict[str, int]] | None = None
    complete: bool = True  # Provider can publish partial rows without confirming the requested scope.


@dataclass(frozen=True)
class Source:
    id: str
    dataset: str
    method: str
    output: str
    # Normal fetch receives start/end and table=Dataset.tables[0], plus provider params.
    fetch: Callable[..., Any]
    parser_id: str | None = None
    params: Mapping[str, Any] = field(default_factory=dict)
    accepts_dry_run: bool = False  # Fetch accepts the execution mode as a keyword.
    periodic: bool = False
    coverage_note: str = ""
    coverage_calendar: tuple[str, str, int] | None = None
    accepts_periods: bool = False


def provider_source(source_id: str, tables: tuple[str, ...], fetch: Callable[..., Any], *,
                    params: Mapping[str, Any] | None = None,
                    dataset: Dataset | None = None, method: str = "api",
                    periodic: bool = False, coverage_note: str = "",
                    coverage_calendar: tuple[str, str, int] | None = None,
                    accepts_periods: bool = False) -> tuple[Dataset, Source]:
    dataset = dataset if dataset is not None else Dataset(source_id, (BUSINESS_TARGET,), tables)
    return dataset, Source(source_id, dataset.id, method, "standard", fetch,
                           params={} if params is None else params, periodic=periodic,
                           coverage_note=coverage_note, coverage_calendar=coverage_calendar,
                           accepts_periods=accepts_periods)


def source_declarations() -> tuple[tuple[tuple[Dataset, Source], ...], tuple[SyncPlan, ...]]:
    from datahub.sources.feeds import akshare, ashare, cftc, eastmoney as structured_em, fred, fuyao, world_tension, xaus

    from datahub.sources.reports import eastmoney

    providers = (fred, akshare, ashare, fuyao, cftc, world_tension, xaus, eastmoney, structured_em)
    return (tuple(entry for provider in providers for entry in provider.DECLARATIONS),
            tuple(plan for provider in providers for plan in provider.PLANS))


@dataclass(frozen=True)
class Parser:
    id: str
    formats: tuple[str, ...]
    dataset: str
    parse: Callable[[Any], Any]
    parse_for_commit: Callable[[Any, Path], Any] | None = None


@dataclass(frozen=True)
class Registry:
    datasets: Mapping[str, Dataset]
    sources: Mapping[str, Source]
    parsers: Mapping[str, Parser]
    targets: Mapping[str, Path]
    plans: Mapping[str, SyncPlan]

    def intake_datasets(self) -> dict[str, Dataset]:
        return {key: dataset for key, dataset in self.datasets.items()
                if dataset.intake is not None and any(target in self.targets for target in dataset.targets)}

    def intake_dataset(self, key: str) -> Dataset | None:
        datasets = self.intake_datasets()
        return datasets.get(key) or next(
            (dataset for dataset in datasets.values() if dataset.intake is not None and key in dataset.intake.aliases), None
        )

    def file_labels(self) -> dict[str, str]:
        return {key: (dataset.intake.label or key) if dataset.intake else key
                for key, dataset in self.intake_datasets().items()}

    def intake_formats(self, dataset: Dataset, kind: str) -> tuple[str, ...]:
        if dataset.intake is None or kind not in dataset.intake.inputs:
            return ()
        if kind == "standard":
            return ("csv",)
        return tuple(dict.fromkeys(fmt for parser in self.parsers.values()
                                   if parser.dataset == dataset.id for fmt in parser.formats))

    def file_hints(self) -> dict[str, str]:
        hints = {}
        for key, dataset in self.intake_datasets().items():
            assert dataset.intake is not None
            kind = "raw" if "raw" in dataset.intake.inputs else "standard"
            formats = self.intake_formats(dataset, kind)
            args = f"<{formats[0]}>" + (" --kind standard" if kind == "standard" else "")
            note = f"{dataset.intake.note}；" if dataset.intake.note else ""
            for table in dataset.tables:
                hints[table] = f"{note}需手工导入：python -m datahub.intake {key} {args} --load"
        return hints

    def resolve_parser(self, dataset: str, format: str | None, parser_id: str | None) -> Parser:
        candidates = [parser for parser in self.parsers.values()
                      if parser.dataset == dataset
                      and (not format or format in parser.formats)
                      and (parser_id is None or parser.id == parser_id)]
        if len(candidates) != 1:
            raise ValueError("找不到唯一适用的解析器，请核对格式或指定 parser_id")
        return candidates[0]

    def scheduled_sources(self) -> Iterable[tuple[Source, Dataset, SyncPlan]]:
        for plan in self.plans.values():
            source = self.sources[plan.source_id]
            yield source, self.datasets[source.dataset], plan

    def scheduled_tables(self, *, enabled_only: bool = False) -> set[str]:
        return {table for _, dataset, plan in self.scheduled_sources()
                if plan.enabled or not enabled_only for table in dataset.tables}

    def manual_tables(self) -> set[str]:
        return self.file_hints().keys() - {table for _, dataset, _ in self.scheduled_sources()
                                          for table in dataset.tables}


_PLAN_ORDER = (
    "shares_history", "vix", "usdcny", "usd_index", "fed_rate", "real_yield_10y",
    "geopolitic_risk", "world_tension", "xau_usd", "csi_all", "csi300", "csi1000",
    "gold_cny", "gold_open_interest", "gold_cot_net_long", "margin_balance",
    "cpi_yoy", "ppi_yoy", "pmi", "cn_money", "retail_sales", "retail_sales_mom",
    "industrial_yoy", "exports_yoy", "stock_market_cap", "gold_cpi_surprise",
    "etf_shares", "company", "stock_daily",
    "adj_factor", "finances", "eastmoney_research", "stock_consensus",
)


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
                  parsers: Iterable[Parser] | None = None,
                  plans: Iterable[SyncPlan] | None = None) -> Registry:
    """装配并校验数据集、目标库、源与解析器之间的引用。"""
    from datahub.sources.reports import originals
    from datahub.sources.manual import monthly, wgc

    paths = {key: Path(path) for key, path in
             ({BUSINESS_TARGET: DB_PATH} if targets is None else targets).items()}
    declarations, default_plans = source_declarations() if datasets is None or sources is None else ((), ())
    ds = _index((*wgc.DATASETS, *(d for d, _ in declarations), *monthly.DECLARATIONS, originals.DATASET)
                if datasets is None else datasets)
    src = _index((s for _, s in declarations)
                 if sources is None else sources)
    production_plans = sources is None and plans is None
    plan_map: dict[str, SyncPlan] = {}
    plan_entries = default_plans if production_plans else (() if plans is None else plans)
    for plan in plan_entries:
        if plan.source_id in plan_map:
            raise ValueError(f"重复的同步计划：{plan.source_id}")
        entry = src.get(plan.source_id)
        if entry is None:
            raise ValueError(f"同步计划引用了未知来源：{plan.source_id}")
        plan_map[plan.source_id] = plan
    if production_plans:
        if set(plan_map) != set(_PLAN_ORDER):
            raise ValueError("同步计划与生产顺序清单不一致")
        plan_map = {key: plan_map[key] for key in _PLAN_ORDER}
    ps = _index((parser for parser in (*wgc.PARSERS, originals.PARSER) if parser.dataset in ds)
                if parsers is None else parsers)
    for entry in ds.values():
        if not entry.targets or any(not target for target in entry.targets):
            raise ValueError(f"数据集 {entry.id} 引用了未知目标")
        writer = entry.write_table or entry.write
        handlers = (entry.validate, writer)
        if (set(entry.inputs) - {"raw", "standard"}
                or (entry.inputs and not all(callable(handler) for handler in handlers))
                or (not entry.inputs and any(handler is not None for handler in (*handlers, entry.differences)))):
            raise ValueError(f"数据集 {entry.id} 的输入种类声明无效")
        if set(entry.difference_modes) - {"preview", "commit", "daily", "backfill"}:
            raise ValueError(f"数据集 {entry.id} 的差异处理模式无效")
        if entry.differences is not None and not callable(entry.differences):
            raise ValueError(f"数据集 {entry.id} 的差异规则不可调用")
        if entry.intake is not None and (
            not entry.intake.inputs or set(entry.intake.inputs) - set(entry.inputs)
            or (entry.write_table is not None and not callable(entry.finish_intake))
        ):
            raise ValueError(f"数据集 {entry.id} 的独立导入声明无效")
        if (not entry.tables or len(set(entry.tables)) != len(entry.tables)
                or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table) for table in entry.tables)):
            raise ValueError(f"数据集 {entry.id} 的目标表声明无效")
    for entry in ps.values():
        if entry.dataset not in ds or "raw" not in ds[entry.dataset].inputs or not entry.formats:
            raise ValueError(f"解析器 {entry.id} 的数据集或格式声明无效")
    raw_datasets = {parser.dataset for parser in ps.values()}
    for entry in ds.values():
        if "raw" in entry.inputs and entry.id not in raw_datasets:
            raise ValueError(f"数据集 {entry.id} 缺少原始输入解析器")
    for entry in src.values():
        if entry.dataset not in ds:
            raise ValueError(f"源 {entry.id} 引用了未知数据集")
        dataset = ds[entry.dataset]
        plan = plan_map.get(entry.id)
        if (plan is not None and plan.backfill is not None
                and (len(dataset.tables) != 1 or entry.output != "standard")):
            raise ValueError(f"计划来源 {entry.id} 的回填需要单表标准输入")
        if plan is not None and not callable(dataset.write_table):
            raise ValueError(f"计划来源 {entry.id} 缺少日更写入契约")
        if entry.output not in dataset.inputs:
            raise ValueError(f"源 {entry.id} 输出了数据集不支持的输入种类：{entry.output}")
        parser = ps.get(entry.parser_id) if entry.parser_id is not None else None
        if entry.output == "raw" and parser is not None and parser.dataset == entry.dataset:
            continue
        if entry.output == "standard" and entry.parser_id is None:
            continue
        raise ValueError(f"源 {entry.id} 的输出种类或解析器声明无效")
    return Registry(ds, src, ps, paths, plan_map)


def hint_for(table: str, *, registry: Registry | None = None) -> str | None:
    return (registry if registry is not None else load_registry()).file_hints().get(table)
