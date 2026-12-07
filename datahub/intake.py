"""注册式导入：格式解析、校验、预览和原子提交。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Literal

import pandas as pd

from datahub import ROOT, pipeline, registration
from datahub.sources.crawlers.eastmoney import DATASET as RESEARCH_DATASET, PdfInput, ReportSource, execute_report, parse_original, pending_originals
from datahub.pipeline import IntakeError as IntakeError
from datahub.registration import Dataset, Registry


def _validate_request(registry: Registry, dataset_id: str, target_id: str, mode: str) -> Dataset:
    dataset = registry.datasets.get(dataset_id)
    if dataset is None or target_id not in dataset.targets or target_id not in registry.targets:
        raise IntakeError("validate", f"未知数据集或不支持的目标：{dataset_id}/{target_id}")
    if mode not in ("preview", "commit"):
        raise IntakeError("validate", f"未知导入模式：{mode}")
    return dataset


def submit(dataset_id: str, target_id: str, *, kind: str, content: Any,
           mode: Literal["preview", "commit"] = "preview", format: str | None = None,
           parser_id: str | None = None, registry: Registry | None = None) -> pipeline.Execution:
    """使用注册声明导入内容。默认只比较，提交时在同一写事务内重新比较。"""
    registry = registry if registry is not None else registration.load_registry()
    dataset = _validate_request(registry, dataset_id, target_id, mode)
    try:
        input_format = format.lower().lstrip(".") if format else None
        parser = registry.resolve_parser(dataset_id, input_format, parser_id) if kind == "raw" else None
        if kind == "standard" and parser_id is not None:
            raise ValueError("标准输入无需解析器")
    except ValueError as exc:
        raise IntakeError("parse", str(exc)) from exc
    if dataset is RESEARCH_DATASET:
        if parser is None:
            raise IntakeError("validate", "研报导入须使用 PDF 解析器")
        return execute_report(registry.targets[target_id], registry.targets[target_id], content,
                              parser=parser, mode=mode)
    return pipeline.execute(dataset, registry.targets[target_id],
                            pipeline.Input(kind, content, input_format, parser), mode=mode)


RAW_DIR = ROOT / "data" / "imports" / "raw"


def submit_file(source: str, path: str | Path, *, kind: str = "raw",
                load: bool = False, registry: Registry | None = None,
                report_source: ReportSource | None = None) -> pipeline.Execution:
    registry = registry if registry is not None else registration.load_registry()
    dataset = registry.intake_dataset(source)
    if dataset is None:
        raise IntakeError("request", f"未知数据集：{source}；可用：{', '.join(registry.intake_datasets())}")
    path = Path(path)
    if not path.is_file():
        raise IntakeError("request", f"文件不存在：{path}")
    if dataset.intake is None or kind not in dataset.intake.inputs:
        raise IntakeError("request", f"数据集 {source} 不接受 {kind} 输入")
    target = registration.BUSINESS_TARGET
    if report_source is not None and dataset.id != "research":
        raise IntakeError("request", "出处参数仅用于研报导入")
    content = PdfInput(path, report_source) if dataset.id == "research" else path
    return submit(dataset.id, target, kind=kind, content=content,
                  mode="commit" if load else "preview",
                  format="csv" if kind == "standard" else path.suffix, registry=registry)


def main(argv: list[str] | None = None, *,
         registry: Registry | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m datahub.intake")
    ap.add_argument("dataset", help="数据集标识，如 cb_holdings")
    ap.add_argument("raw", nargs="?", help="原始文件路径")
    ap.add_argument("--load", action="store_true", help="解析后写入数据库")
    ap.add_argument("--dry-run", action="store_true", help="仅预览，优先于 --load")
    ap.add_argument("--kind", choices=("raw", "standard"), default="raw",
                    help="输入类型（按注册数据集选择）")
    ap.add_argument("--db", type=Path, help="研报 SQLite 路径")
    for field in ("source", "info-code", "title", "org", "date", "url"):
        ap.add_argument("--" + field)
    parse_options = ap.add_mutually_exclusive_group()
    parse_options.add_argument("--parse-hash", help="解析指定的已登记 PDF")
    parse_options.add_argument("--parse-pending", type=int, metavar="LIMIT", help="解析至多 LIMIT 份待解析原件")
    a = ap.parse_args(argv)
    load = a.load and not a.dry_run
    try:
        metadata = (a.source, a.info_code, a.title, a.org, a.date, a.url)
        report_source = None
        if any(value is not None for value in metadata):
            if not a.source or not a.info_code:
                raise IntakeError("request", "出处须提供 --source 和 --info-code")
            report_source = ReportSource(a.source, a.info_code, a.title or "", a.org or "",
                                         a.date or "", a.url or "")
        if a.db is not None:
            if a.dataset != "research" or registry is not None:
                raise IntakeError("request", "--db 仅用于绑定研报导入库")
            registry = registration.load_registry(targets={registration.BUSINESS_TARGET: a.db})
        if a.parse_hash is not None or a.parse_pending is not None:
            if a.dataset != "research" or a.raw or a.dry_run or not a.load or report_source:
                raise IntakeError("request", "解析已登记文件请用 research --load，不传文件或出处")
            registry = registry if registry is not None else registration.load_registry()
            db = registry.targets[registration.BUSINESS_TARGET]
            digests = [a.parse_hash] if a.parse_hash else pending_originals(db, a.parse_pending)
            failed = 0
            for digest in digests:
                try:
                    execution = parse_original(db, digest)
                    print(f"{digest}：新增 {execution.written_rows} 页")
                except IntakeError as exc:
                    print(f"{digest} 解析失败（{exc.stage}）：{exc}", file=sys.stderr)
                    failed += 1
            return int(failed > 0)
        if not a.raw:
            raise IntakeError("request", "须提供原始文件或已登记原件筛选")
        result = submit_file(a.dataset, a.raw, kind=a.kind, load=load, registry=registry,
                             report_source=report_source)
    except (IntakeError, ValueError, OSError) as exc:
        stage = exc.stage if isinstance(exc, IntakeError) else "request"
        print(f"导入失败（{stage}）：{exc}", file=sys.stderr)
        if isinstance(exc, IntakeError) and exc.committed:
            print(f"已提交：{exc.committed}", file=sys.stderr)
        return 2 if stage == "request" else 1
    print(f"数据集 {a.dataset}，解析 {result.parsed_rows} 行")
    for table, changes in result.changes.items():
        print(f"  {table} 新增/修订 {len(changes)} 行")
        if not {"date", "value"}.issubset(changes.columns):
            continue
        rows = changes.tail(6) if load else changes
        for day, value in rows[["date", "value"]].itertuples(index=False, name=None):
            print(f"    {day.date()}  {value:,.12g}")
    if isinstance(result.data, dict) and "report_original" in result.data:
        print("  SHA-256", result.data["report_original"].iloc[0]["sha256"])
    print(f"  已写入数据库（{result.written_rows} 行）" if load else "  （未入库；加 --load 写入数据库）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
