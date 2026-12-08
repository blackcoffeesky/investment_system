"""Dataset validation and transaction execution shared by intake and daily updates."""
from contextlib import closing, nullcontext
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
import sqlite3
from typing import Any, Callable, Literal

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
class PreparedInput:
    """Parser output with an optional intake-only artifact publication step."""

    content: Any
    before_write: Callable[[sqlite3.Connection], None]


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


def _prepare(dataset: Dataset, request: Input) -> tuple[
    pd.DataFrame | dict[str, pd.DataFrame], dict[str, pd.DataFrame],
    Callable[[sqlite3.Connection], None] | None,
]:
    try:
        if request.kind not in dataset.inputs:
            raise ValueError(f"数据集 {dataset.id} 不接受 {request.kind} 输入")
        parsed = _parse(request)
    except Exception as exc:
        raise IntakeError("parse", str(exc)) from exc

    before_write = None
    if isinstance(parsed, PreparedInput):
        before_write = parsed.before_write
        parsed = parsed.content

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
    return data, frames, before_write


def prepare(dataset: Dataset, request: Input) -> tuple[
    pd.DataFrame | dict[str, pd.DataFrame], dict[str, pd.DataFrame]
]:
    """Parse and validate without opening a write transaction."""
    data, frames, _ = _prepare(dataset, request)
    return data, frames


def execute(dataset: Dataset, target: Path | sqlite3.Connection, request: Input, *,
            mode: Literal["preview", "commit", "daily"], end: str | None = None) -> Execution:
    """Execute a validated request against a bound path or an idle connection.

    Daily commits per table. Intake commits differences and metadata together.
    Borrowed connections remain open and existing transactions are rejected.
    """
    if mode not in ("preview", "commit", "daily"):
        raise IntakeError("validate", f"未知处理模式：{mode}")
    if isinstance(target, sqlite3.Connection) and target.in_transaction:
        raise IntakeError("validate", "处理流程需要空闲的数据库连接")

    writer, differences = dataset.write_table, dataset.differences
    cutoff = None
    if mode == "daily":
        if writer is None:
            raise IntakeError("validate", "日更需要逐表 writer")
        if dataset.daily_cutoff == "date":
            if end is None:
                raise IntakeError("validate", "带日期的日更需要截止日")
            try:
                cutoff = pd.Timestamp(end)
                if pd.isna(cutoff) or cutoff.tzinfo is not None:
                    raise ValueError("截止日须为无时区日期")
            except (TypeError, ValueError) as exc:
                raise IntakeError("validate", str(exc)) from exc
    elif differences is None:
        raise IntakeError("validate", "独立导入需要差异计算规则")
    elif mode == "commit" and (
        (writer is not None and dataset.finish_intake is None)
        or (writer is None and dataset.write is None)
    ):
        raise IntakeError("validate", "缺少独立提交写入规则")
    data, frames, before_write = _prepare(dataset, request)
    if mode == "daily" and before_write is not None:
        raise IntakeError("validate", "日更不接受独立导入的文件发布回调")
    changes = frames
    if cutoff is not None:
        try:
            if any("date" not in frame for frame in frames.values()):
                raise ValueError("当前带日期日更需要含 date 的规范化表")
            changes = {table: frame.loc[frame["date"] <= cutoff] for table, frame in frames.items()}
        except Exception as exc:
            raise IntakeError("validate", str(exc)) from exc

    committed: dict[str, int] = {}
    try:
        if mode == "preview" and isinstance(target, Path) and not target.exists():
            assert differences is not None
            return Execution(data, differences(None, frames), committed)
        connection = (closing(connect(target, readonly=mode == "preview"))
                      if isinstance(target, Path) else nullcontext(target))
        with connection as con:
            if mode == "preview":
                assert differences is not None
                return Execution(data, differences(con, frames), committed)
            if mode == "daily":
                assert writer is not None
                for table in dataset.tables:
                    con.execute("BEGIN")
                    try:
                        count = writer(con, table, changes[table])
                        con.commit()
                    except Exception:
                        con.rollback()
                        raise
                    committed[table] = count
                return Execution(data, changes, committed)
            assert differences is not None
            # Acquire the write lock before comparing against current rows.
            con.execute("BEGIN IMMEDIATE")
            try:
                changes = differences(con, frames)
                if before_write is not None:
                    before_write(con)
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
