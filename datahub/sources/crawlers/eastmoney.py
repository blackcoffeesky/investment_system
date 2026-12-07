"""Eastmoney report discovery, PDF intake, and research dataset contracts."""

from dataclasses import astuple, dataclass
from datetime import date as Date
from functools import partial
from pathlib import Path
import re
import sqlite3

import pandas as pd
import requests

from datahub.core.schema import REPORT_COLUMNS, REPORT_TABLES
from datahub.core.write import write_reports
from datahub.parsers.pdf_text import DocumentText, parse_pdf
from datahub.registration import BUSINESS_TARGET, Dataset, IntakeOptions, Parser, Source, SyncItem, SyncPlan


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


SOURCE_NAME = "东方财富"
MAX_PDF_BYTES = 30 * 1024 * 1024


def report_source(info_code: str, *, title: str = "", org: str = "", date: str = "") -> ReportSource:
    if not re.fullmatch(r"AP[0-9]{8,24}", info_code):
        raise ValueError(f"无效的东方财富研报 ID：{info_code!r}")
    url = f"https://data.eastmoney.com/report/info/{info_code}.html"
    return ReportSource(SOURCE_NAME, info_code, title, org, date, url)


def _download(origin: ReportSource) -> PdfInput:
    url = f"https://pdf.dfcfw.com/pdf/H3_{origin.info_code}_1.pdf"
    headers = {"Referer": origin.url, "Accept": "application/pdf", "User-Agent": "Mozilla/5.0"}
    payload = bytearray()
    with requests.get(url, headers=headers, timeout=(10, 30), stream=True) as response:
        response.raise_for_status()
        for chunk in response.iter_content(chunk_size=65536):
            payload.extend(chunk)
            if len(payload) > MAX_PDF_BYTES:
                raise ValueError("研报 PDF 超过 30 MiB")
            if len(payload) >= 5 and not payload.startswith(b"%PDF-"):
                raise ValueError("下载响应不是 PDF")
    if not payload.startswith(b"%PDF-"):
        raise ValueError("下载响应不是 PDF")
    return PdfInput(bytes(payload), origin)


def fetch(start: str, end: str, table: str, *, info_code: str | None = None,
          max_pages: int | str = 30) -> list[SyncItem]:
    """Discover unique reports by inclusive publication date, deferring each PDF download."""
    first, last = Date.fromisoformat(start), Date.fromisoformat(end)
    if first > last or table != DATASET.tables[0] or int(max_pages) < 1:
        raise ValueError("研报日期范围、目标表或分页上限无效")
    if info_code is not None:
        report_source(info_code)
    reports: dict[str, ReportSource] = {}
    page_size = 50
    for category in (0, 1, 2):
        for page in range(1, int(max_pages) + 1):
            params = {"industryCode": "*", "industry": "*", "pageNo": page,
                      "pageSize": page_size, "qType": category, "beginTime": start, "endTime": end}
            response = requests.get("https://reportapi.eastmoney.com/report/list", params=params,
                                    headers={"User-Agent": "Mozilla/5.0"}, timeout=(10, 30))
            response.raise_for_status()
            payload = response.json()
            records = payload.get("data")
            if not isinstance(records, list):
                raise ValueError("东方财富研报清单响应缺少 data 列表")
            for record in records:
                code = record["infoCode"]
                published = Date.fromisoformat(record["publishDate"][:10])
                if not first <= published <= last or (info_code is not None and code != info_code):
                    continue
                if code not in reports:
                    reports[code] = report_source(code, title=record.get("title") or "",
                                                  org=record.get("orgSName") or record.get("orgName") or "",
                                                  date=published.isoformat())
            pages = payload.get("TotalPage") or payload.get("totalPage")
            if not records and pages is not None and page < int(pages):
                raise ValueError("东方财富研报清单在分页结束前返回空页")
            if not records or (pages is not None and page >= int(pages)) or (
                pages is None and len(records) < page_size
            ):
                break
        else:
            raise ValueError(f"东方财富研报类别 {category} 超过分页上限，未完成日期窗口")
    return [SyncItem(code, partial(_download, origin)) for code, origin in reports.items()]


DECLARATIONS = ((DATASET, Source("eastmoney_research", DATASET.id, "web", "raw",
                                 fetch, parser_id=PARSER.id)),)
PLANS = (SyncPlan("eastmoney_research", "documents", commit_policy="items"),)
