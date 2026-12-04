"""注册式导入：输入获取、格式解析、校验、预览和原子提交。"""

from __future__ import annotations

import argparse
import sys
from contextlib import closing
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, Mapping, NamedTuple

import pandas as pd

from datahub import ROOT, registration
from datahub.core.conn import connect
from datahub.registration import Dataset, Registry


class IntakeError(ValueError):
    def __init__(self, stage: str, message: str):
        self.stage = stage
        super().__init__(message)


@dataclass(frozen=True)
class IntakeResult:
    dataset_id: str
    target_id: str
    data: pd.DataFrame | dict[str, pd.DataFrame]
    changes: dict[str, pd.DataFrame]
    written: dict[str, int]
    provenance: Mapping[str, Any]


def _parse(registry: Registry, dataset_id: str, kind: str, content: Any,
           format: str | None, parser_id: str | None) -> Any:
    input_format = format.lower().lstrip(".") if format else None
    if kind == "standard":
        if parser_id is not None:
            raise ValueError("标准输入无需解析器")
        if input_format == "csv":
            stream = BytesIO(content) if isinstance(content, bytes) else content
            return pd.read_csv(stream, encoding="utf-8-sig", comment="#", dtype={"date": str})
        if input_format is not None:
            raise ValueError(f"未知标准格式：{input_format}")
        return content
    if kind != "raw":
        raise ValueError(f"未知输入类型：{kind}")
    candidates = [entry for entry in registry.parsers.values()
                  if entry.dataset == dataset_id
                  and (not input_format or input_format in entry.formats)
                  and (parser_id is None or entry.id == parser_id)]
    if len(candidates) != 1:
        raise ValueError("找不到唯一适用的解析器，请核对格式或指定 parser_id")
    return candidates[0].parse(content)


def _validate_request(registry: Registry, dataset_id: str, target_id: str, mode: str) -> Dataset:
    dataset = registry.datasets.get(dataset_id)
    if dataset is None or target_id not in dataset.targets or target_id not in registry.targets:
        raise IntakeError("validate", f"未知数据集或不支持的目标：{dataset_id}/{target_id}")
    if mode not in ("preview", "commit"):
        raise IntakeError("validate", f"未知导入模式：{mode}")
    return dataset


def submit(dataset_id: str, target_id: str, *, kind: str, content: Any,
           provenance: Mapping[str, Any], mode: str = "preview", format: str | None = None,
           parser_id: str | None = None, registry: Registry | None = None) -> IntakeResult:
    """使用注册声明导入内容。默认只比较，提交时在同一写事务内重新比较。"""
    registry = registry if registry is not None else registration.load_registry()
    dataset = _validate_request(registry, dataset_id, target_id, mode)
    try:
        if kind not in dataset.inputs:
            raise ValueError(f"数据集 {dataset_id} 不接受 {kind} 输入")
        parsed = _parse(registry, dataset_id, kind, content, format, parser_id)
    except Exception as exc:
        raise IntakeError("parse", str(exc)) from exc
    validate, differences, write = dataset.validate, dataset.differences, dataset.write
    if validate is None or differences is None or write is None:
        raise IntakeError("validate", f"数据集 {dataset_id} 未配置独立导入")
    try:
        data = validate(parsed)
        frames = data if isinstance(data, dict) else {dataset.tables[0]: data}
        if set(frames) != set(dataset.tables):
            raise ValueError("标准数据与目标表声明不一致")
    except Exception as exc:
        raise IntakeError("validate", str(exc)) from exc
    path = registry.targets[target_id]
    written = dict.fromkeys(dataset.tables, 0)
    try:
        if mode == "preview":
            if path.exists():
                with closing(connect(path, readonly=True)) as con:
                    changes = differences(con, frames)
            else:
                changes = differences(None, frames)
        else:
            with closing(connect(path)) as con, con:
                con.execute("BEGIN IMMEDIATE")
                changes = differences(con, frames)
                if any(not rows.empty for rows in changes.values()):
                    written.update(write(con, changes))
    except Exception as exc:
        raise IntakeError("write", str(exc)) from exc
    return IntakeResult(dataset_id, target_id, data, changes, written, provenance)


def run_source(source_id: str, target_id: str, *, params: Mapping[str, Any],
               mode: str = "preview", registry: Registry | None = None) -> IntakeResult:
    """获取注册源的内容，再交给同一条导入链。"""
    registry = registry if registry is not None else registration.load_registry()
    source = registry.sources.get(source_id)
    if source is None:
        raise IntakeError("fetch", f"未知数据源：{source_id}")
    dataset = _validate_request(registry, source.dataset, target_id, mode)
    if source.output not in dataset.inputs:
        raise IntakeError("validate", f"数据集 {dataset.id} 未配置独立导入")
    try:
        content = source.fetch(**{**source.params, **params})
    except Exception as exc:
        raise IntakeError("fetch", str(exc)) from exc
    return submit(source.dataset, target_id, kind=source.output, content=content, mode=mode,
                  provenance={"source_id": source_id, "method": source.method, "params": dict(params)},
                  parser_id=source.parser_id, registry=registry)


RAW_DIR = ROOT / "data" / "imports" / "raw"
COMMITTED_ARTIFACT_FAILED = 3


class RegisteredRun(NamedTuple):
    code: int
    written: int = 0
    parsed: int = 0
    changes: pd.DataFrame | None = None


def _run_registered(dataset: Dataset, path: Path, *, load: bool,
                    dry_run: bool, kind: str, origin: str, registry: Registry, export: Path | None) -> RegisteredRun:
    mode = "commit" if load and not dry_run else "preview"
    try:
        result = submit(dataset.id, registration.BUSINESS_TARGET, kind=kind, content=path,
                        provenance={"origin": origin, "path": str(path)},
                        mode=mode, format="csv" if kind == "standard" else path.suffix,
                        registry=registry)
    except IntakeError as exc:
        print(f"导入失败（{exc.stage}）：{exc}", file=sys.stderr)
        return RegisteredRun(1)
    multi = len(dataset.tables) > 1
    frames = result.data if isinstance(result.data, dict) else {dataset.tables[0]: result.data}
    parsed = sum(len(frame) for frame in frames.values())
    changes = pd.concat([result.changes[table].assign(table=table) for table in dataset.tables],
                        ignore_index=True) if multi else result.changes[dataset.tables[0]]
    print(f"数据集 {dataset.id} → 表 {', '.join(dataset.tables)}")
    for table in dataset.tables:
        data = frames[table]
        rows = result.changes[table]
        if not data.empty:
            print(f"  解析出 {len(data)} 行：{data['date'].iloc[0].date()} ~ {data['date'].iloc[-1].date()}")
        if multi:
            print(f"  {table}")
        print(f"  新增/修订 {len(rows)} 行" + ("" if len(rows) else "（库已是最新）"))
        display = rows.tail(6) if mode == "commit" else rows
        for day, value in display[["date", "value"]].itertuples(index=False, name=None):
            print(f"    {day.date()}  {value:,.12g}")
    written = sum(result.written.values())
    if mode == "commit":
        print(f"  已写入数据库 {', '.join(dataset.tables)}（{written} 行）")
    else:
        print("  （未入库；加 --load 写入数据库）")
    if export is not None:
        out = changes.assign(date=changes["date"].dt.strftime("%Y-%m-%d"))
        try:
            export.parent.mkdir(parents=True, exist_ok=True)
            out.to_csv(export, index=False, encoding="utf-8-sig")
        except OSError as exc:
            status = "数据库已提交" if mode == "commit" else "本次未写入数据库"
            print(f"  CSV 导出失败，{status}（{written} 行）：{export}：{exc}", file=sys.stderr)
            return RegisteredRun(COMMITTED_ARTIFACT_FAILED if mode == "commit" else 1,
                                 written, parsed, changes)
        print(f"  写出 {export}")
    return RegisteredRun(0, written, parsed, changes)


def run_report(key: str, raw: str, load: bool = False, dry_run: bool = False, *,
               kind: str = "raw", origin: str = "manual_cli",
               registry: Registry | None = None, export: Path | None = None) -> RegisteredRun:
    registry = registry if registry is not None else registration.load_registry()
    dataset = registry.intake_dataset(key)
    if dataset is None:
        print(f"未知数据集：{key}；可用：{', '.join(registry.intake_datasets())}", file=sys.stderr)
        return RegisteredRun(2)
    path = Path(raw)
    if not path.exists():
        print(f"文件不存在：{path}", file=sys.stderr)
        return RegisteredRun(2)
    if kind not in dataset.inputs:
        print(f"数据集 {key} 不接受 {kind} 输入", file=sys.stderr)
        return RegisteredRun(2)
    return _run_registered(dataset, path, load=load, dry_run=dry_run, kind=kind,
                          origin=origin, registry=registry, export=export)


def run(key: str, raw: str, load: bool = False, dry_run: bool = False, *,
        kind: str = "raw", origin: str = "manual_cli",
        registry: Registry | None = None, export: Path | None = None) -> int:
    return run_report(key, raw, load, dry_run, kind=kind, origin=origin, registry=registry, export=export).code


def main(argv: list[str] | None = None, *, origin: str = "manual_cli",
         registry: Registry | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m datahub.intake")
    ap.add_argument("dataset", help="数据集标识，如 cb_holdings")
    ap.add_argument("raw", help="原始文件路径")
    ap.add_argument("--load", action="store_true", help="解析后写入数据库")
    ap.add_argument("--dry-run", action="store_true", help="仅预览，优先于 --load")
    ap.add_argument("--kind", choices=("raw", "standard"), default="raw",
                    help="输入类型（按注册数据集选择）")
    ap.add_argument("--export", type=Path, metavar="CSV", help="显式导出本次差异")
    a = ap.parse_args(argv)
    return run(a.dataset, a.raw, load=a.load, dry_run=a.dry_run, kind=a.kind, origin=origin, registry=registry, export=a.export)


if __name__ == "__main__":
    sys.modules.setdefault("datahub.intake", sys.modules[__name__])
    from datahub.intake import main as _main

    raise SystemExit(_main())
