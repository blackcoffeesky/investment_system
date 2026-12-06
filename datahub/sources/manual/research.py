"""Research PDF dataset and its raw input adapter."""
from dataclasses import astuple, dataclass
from pathlib import Path
import sqlite3

import pandas as pd

from datahub.core.schema import REPORT_COLUMNS, REPORT_TABLES
from datahub.core.write import write_reports
from datahub.parsers.pdf_text import DocumentText, parse_pdf
from datahub.registration import Dataset, IntakeOptions, Parser, BUSINESS_TARGET


@dataclass(frozen=True)
class ReportSource:
    source: str
    info_code: str
    title: str
    org: str
    date: str
    url: str


_KEYS = {
    "report_original": ("sha256",),
    "report_source": ("sha256", "source", "info_code"),
    "report_parse": ("sha256", "parser_id", "parser_version"),
}


def differences(con: sqlite3.Connection | None,
                frames: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    if con is None:
        return frames
    existing = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    changes = frames.copy()
    for table, keys in _KEYS.items():
        frame = frames[table]
        if frame.empty or table not in existing:
            continue
        row = tuple(frame.iloc[0][key] for key in keys)
        where = " AND ".join(f"{key}=?" for key in keys)
        columns = REPORT_COLUMNS[table]
        previous = con.execute(f"SELECT {', '.join(columns)} FROM {table} WHERE {where}", row).fetchone()
        if previous is not None and (
            table != "report_source" or tuple(previous) == tuple(frame.iloc[0])
        ):
            changes[table] = frame.iloc[:0]
    if changes["report_parse"].empty:
        changes["report_page"] = frames["report_page"].iloc[:0]
    return changes


@dataclass(frozen=True)
class PdfInput:
    payload: str | Path | bytes
    source: ReportSource | None = None


def parse(content: PdfInput | str | Path | bytes) -> tuple[DocumentText, ReportSource | None]:
    request = content if isinstance(content, PdfInput) else PdfInput(content)
    result = parse_pdf(request.payload)
    if result.status != "complete":
        errors = [f"page {page.page_number}: {page.error}" for page in result.pages
                  if page.status == "failed"]
        raise ValueError(f"{result.status}: {result.error or ', '.join(errors)}")
    return result, request.source


def normalize(parsed: tuple[DocumentText, ReportSource | None]) -> dict[str, pd.DataFrame]:
    result, source = parsed
    if (result.status != "complete" or result.sha256 is None or result.page_count is None
            or result.page_count < 1
            or [page.page_number for page in result.pages] != list(range(1, result.page_count + 1))
            or any(page.status not in ("text", "no_text") for page in result.pages)):
        raise ValueError("研报必须完整并保留连续的物理页码")
    if source is not None and (not source.source.strip() or not source.info_code.strip()):
        raise ValueError("出处须提供 source 和 info_code")
    key = (result.sha256, result.parser_id, result.parser_version)
    return {
        "report_original": pd.DataFrame([key[:1]], columns=REPORT_COLUMNS["report_original"]),
        "report_source": pd.DataFrame(
            [(result.sha256, *astuple(source))] if source is not None else [],
            columns=REPORT_COLUMNS["report_source"],
        ),
        "report_parse": pd.DataFrame([(*key, result.page_count)],
                                     columns=REPORT_COLUMNS["report_parse"]),
        "report_page": pd.DataFrame(
            [(*key, page.page_number, page.text, page.status) for page in result.pages],
            columns=REPORT_COLUMNS["report_page"],
        ),
    }


DATASET = Dataset("research", (BUSINESS_TARGET,), REPORT_TABLES, validate=normalize,
                  differences=differences, write=write_reports, inputs=("raw",),
                  intake=IntakeOptions(("raw",)), daily_cutoff="none")
PARSER = Parser("research_pdf", ("pdf",), DATASET.id, parse)
