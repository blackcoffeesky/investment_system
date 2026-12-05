"""Dataset validation and transaction execution shared by intake and daily updates."""
from contextlib import closing, nullcontext
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
import sqlite3
from typing import Any, Literal

import pandas as pd

from datahub.core.conn import connect
from datahub.registration import Dataset, Parser


class IntakeError(ValueError):
    def __init__(self, stage: str, message: str, committed: dict[str, int] | None = None):
        self.stage = stage
        self.committed = committed or {}
        super().__init__(message)


@dataclass(frozen=True)
class Input:
    kind: str
    content: Any
    format: str | None = None
    parser: Parser | None = None


@dataclass(frozen=True)
class Execution:
    data: pd.DataFrame | dict[str, pd.DataFrame]
    changes: dict[str, pd.DataFrame]
    committed: dict[str, int]


def _parse(request: Input) -> Any:
    kind, content, input_format = request.kind, request.content, request.format
    if kind == "standard":
        if request.parser is not None:
            raise ValueError("标准输入无需解析器")
        if input_format == "csv":
            stream = BytesIO(content) if isinstance(content, bytes) else content
            return pd.read_csv(stream, encoding="utf-8-sig", comment="#", dtype={"date": str})
        if input_format is not None:
            raise ValueError(f"未知标准格式：{input_format}")
        return content
    if kind != "raw" or request.parser is None:
        raise ValueError(f"未知输入类型：{kind}")
    return request.parser.parse(content)


def execute(dataset: Dataset, target: Path | sqlite3.Connection, request: Input, *,
            mode: Literal["preview", "commit", "daily"], end: str | None = None) -> Execution:
    """Validate before opening a write transaction. Daily may borrow the update connection."""
    try:
        if request.kind not in dataset.inputs:
            raise ValueError(f"数据集 {dataset.id} 不接受 {request.kind} 输入")
        parsed = _parse(request)
    except Exception as exc:
        raise IntakeError("parse", str(exc)) from exc

    validate, differences = dataset.validate, dataset.differences
    try:
        if validate is None or differences is None:
            raise ValueError(f"数据集 {dataset.id} 未配置数据处理")
        data = validate(parsed)
        frames = data if isinstance(data, dict) else {dataset.tables[0]: data}
        if set(frames) != set(dataset.tables):
            raise ValueError("标准数据与目标表声明不一致")
    except Exception as exc:
        raise IntakeError("validate", str(exc)) from exc

    committed: dict[str, int] = {}
    try:
        if mode == "preview" and isinstance(target, Path) and not target.exists():
            return Execution(data, differences(None, frames), committed)
        connection = (closing(connect(target, readonly=mode == "preview"))
                      if isinstance(target, Path) else nullcontext(target))
        with connection as con:
            if mode == "preview":
                return Execution(data, differences(con, frames), committed)
            if mode == "daily":
                if dataset.write_table is None or end is None:
                    raise ValueError("日更需要逐表 writer 和截止日")
                cutoff = pd.Timestamp(end)
                changes = {table: frame.loc[frame["date"] <= cutoff] for table, frame in frames.items()}
                for table in dataset.tables:
                    con.execute("BEGIN")
                    try:
                        count = dataset.write_table(con, table, changes[table])
                        con.commit()
                    except Exception:
                        con.rollback()
                        raise
                    committed[table] = count
                return Execution(data, changes, committed)
            with con:
                con.execute("BEGIN IMMEDIATE")
                changes = differences(con, frames)
                counts: dict[str, int] = {}
                if any(not rows.empty for rows in changes.values()):
                    if dataset.write_table is not None:
                        if dataset.finish_intake is None:
                            raise ValueError("缺少导入元数据写入规则")
                        counts = {table: dataset.write_table(con, table, changes[table])
                                  for table in dataset.tables if not changes[table].empty}
                        dataset.finish_intake(con, tuple(counts))
                    elif dataset.write is not None:
                        counts = dataset.write(con, changes)
                    else:
                        raise ValueError("缺少数据集写入规则")
            committed.update(counts)
    except Exception as exc:
        raise IntakeError("write", str(exc), committed) from exc
    return Execution(data, changes, committed)
