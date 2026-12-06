"""Research PDF dataset and its raw input adapter."""
from dataclasses import astuple, dataclass
from pathlib import Path

import pandas as pd

from datahub.core.research import TABLES, ReportSource, differences, write_reports
from datahub.parsers.pdf_text import DocumentText, parse_pdf
from datahub.registration import Dataset, IntakeOptions, Parser, RESEARCH_TARGET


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
        "report_original": pd.DataFrame([key[:1]], columns=["sha256"]),
        "report_source": pd.DataFrame(
            [(result.sha256, *astuple(source))] if source is not None else [],
            columns=["sha256", "source", "info_code", "title", "org", "date", "url"],
        ),
        "report_parse": pd.DataFrame([(*key, result.page_count)],
                                     columns=["sha256", "parser_id", "parser_version", "page_count"]),
        "report_page": pd.DataFrame(
            [(*key, page.page_number, page.text, page.status) for page in result.pages],
            columns=["sha256", "parser_id", "parser_version", "page_number", "text", "status"],
        ),
    }


DATASET = Dataset("research", (RESEARCH_TARGET,), TABLES, validate=normalize,
                  differences=differences, write=write_reports, inputs=("raw",),
                  intake=IntakeOptions(("raw",)), daily_cutoff="none")
PARSER = Parser("research_pdf", ("pdf",), DATASET.id, parse)
