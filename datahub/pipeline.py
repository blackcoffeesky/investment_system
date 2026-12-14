"""Dataset validation and transaction execution shared by intake and daily updates."""
from contextlib import closing, nullcontext
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
import sqlite3
from typing import Any, Literal

import pandas as pd

from datahub.core.conn import connect
from datahub.registration import Dataset, Parser, WriteMode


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


    @property
    def parsed_rows(self) -> int:
        return sum(map(len, self.data.values())) if isinstance(self.data, dict) else len(self.data)

    @property
    def written_rows(self) -> int:
        return sum(self.committed.values())

    def flat_changes(self) -> pd.DataFrame:
        if len(self.changes) == 1:
            return next(iter(self.changes.values()))
        return pd.concat([frame.assign(table=table) for table, frame in self.changes.items()],
                         ignore_index=True)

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


def prepare(dataset: Dataset, request: Input) -> tuple[
    pd.DataFrame | dict[str, pd.DataFrame], dict[str, pd.DataFrame],
]:
    try:
        if request.kind not in dataset.inputs:
            raise ValueError(f"数据集 {dataset.id} 不接受 {request.kind} 输入")
        parsed = _parse(request)
    except IntakeError:
        raise
    except Exception as exc:
        raise IntakeError("parse", str(exc)) from exc

    validate = dataset.validate
    try:
        if validate is None:
            raise ValueError(f"数据集 {dataset.id} 未配置数据处理")
        data = validate(parsed)
        frames = data if isinstance(data, dict) else {dataset.tables[0]: data}
        if set(frames) != set(dataset.tables):
            raise ValueError("标准数据与目标表声明不一致")
    except Exception as exc:
        raise IntakeError("validate", str(exc)) from exc
    return data, frames


def compares(dataset: Dataset, mode: WriteMode) -> bool:
    return dataset.differences is not None and mode in dataset.difference_modes


def select_changes(dataset: Dataset, con: sqlite3.Connection | None,
                   frames: dict[str, pd.DataFrame], *, mode: WriteMode) -> dict[str, pd.DataFrame]:
    """A read-only comparison in the caller's transaction, or return all input."""
    rule = dataset.differences
    if rule is None or mode not in dataset.difference_modes:
        return frames
    tables = set(frames)
    changes = rule(con, frames)
    if not isinstance(changes, dict) or set(changes) != tables or any(
        not isinstance(frame, pd.DataFrame) for frame in changes.values()
    ):
        raise ValueError("差异结果必须保留所有候选目标表并返回 DataFrame")
    return changes


def execute(dataset: Dataset, target: Path | sqlite3.Connection, request: Input, *,
            mode: Literal["preview", "commit", "daily"]) -> Execution:
    """Execute a validated request against a bound path or an idle connection.

    Daily commits validated source rows per table without date clipping.
    Intake commits differences and metadata together.
    Borrowed connections remain open and existing transactions are rejected.
    """
    if mode not in ("preview", "commit", "daily"):
        raise IntakeError("validate", f"未知处理模式：{mode}")
    if isinstance(target, sqlite3.Connection) and target.in_transaction:
        raise IntakeError("validate", "处理流程需要空闲的数据库连接")

    writer = dataset.write_table
    if mode == "daily":
        if writer is None:
            raise IntakeError("validate", "日更需要逐表 writer")
    elif dataset.intake is None:
        raise IntakeError("validate", "未声明独立导入，不能预览或提交差异")
    elif mode == "commit" and (
        (writer is not None and dataset.finish_intake is None)
        or (writer is None and dataset.write is None)
    ):
        raise IntakeError("validate", "缺少独立提交写入规则")
    data, frames = prepare(dataset, request)

    committed: dict[str, int] = {}
    try:
        if mode == "preview" and isinstance(target, Path) and not target.exists():
            return Execution(data, select_changes(dataset, None, frames, mode=mode), committed)
        connection = (closing(connect(target, readonly=mode == "preview"))
                      if isinstance(target, Path) else nullcontext(target))
        with connection as con:
            if mode == "preview":
                if isinstance(target, sqlite3.Connection):
                    previous = int(con.execute("PRAGMA query_only").fetchone()[0])
                    con.execute("PRAGMA query_only=ON")
                    try:
                        changes = select_changes(dataset, con, frames, mode=mode)
                    finally:
                        con.execute(f"PRAGMA query_only={previous}")
                else:
                    changes = select_changes(dataset, con, frames, mode=mode)
                return Execution(data, changes, committed)
            if mode == "daily":
                assert writer is not None
                changes = {}
                compare = compares(dataset, mode)
                for table in dataset.tables:
                    con.execute("BEGIN IMMEDIATE" if compare else "BEGIN")
                    try:
                        selected = select_changes(dataset, con, {table: frames[table]}, mode=mode)
                        rows = selected[table]
                        count = 0 if compare and rows.empty else writer(con, table, rows)
                        con.commit()
                    except Exception:
                        con.rollback()
                        raise
                    committed[table] = count
                    changes[table] = rows
                return Execution(data, changes, committed)
            # Acquire the write lock before comparing against current rows.
            con.execute("BEGIN IMMEDIATE")
            try:
                changes = select_changes(dataset, con, frames, mode=mode)
                counts: dict[str, int] = {}
                if any(not rows.empty for rows in changes.values()):
                    if writer is not None:
                        assert dataset.finish_intake is not None
                        counts = {table: writer(con, table, changes[table])
                                  for table in dataset.tables if not changes[table].empty}
                        dataset.finish_intake(con, tuple(counts))
                    else:
                        assert dataset.write is not None
                        counts = dataset.write(con, changes)
                con.commit()
            except Exception:
                con.rollback()
                raise
            committed.update(counts)
    except Exception as exc:
        raise IntakeError("write", str(exc), committed) from exc
    return Execution(data, changes, committed)
