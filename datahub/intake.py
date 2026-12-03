"""注册式导入：输入获取、格式解析、校验、预览和原子提交。"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from io import BytesIO
from typing import Any, Mapping

import pandas as pd

from datahub import registration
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
            return pd.read_csv(stream, encoding="utf-8-sig", dtype={"date": str})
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
