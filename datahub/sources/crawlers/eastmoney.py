"""Fetch an explicitly identified Eastmoney report PDF."""
import re

import requests

from datahub.registration import Source
from datahub.sources.manual.research import DATASET, PARSER, PdfInput, ReportSource

SOURCE_NAME = "东方财富"
MAX_PDF_BYTES = 30 * 1024 * 1024


def report_source(info_code: str, *, title: str = "", org: str = "", date: str = "") -> ReportSource:
    if not re.fullmatch(r"AP[0-9]{8,24}", info_code):
        raise ValueError(f"无效的东方财富研报 ID：{info_code!r}")
    url = f"https://data.eastmoney.com/report/info/{info_code}.html"
    return ReportSource(SOURCE_NAME, info_code, title, org, date, url)


def fetch(*, info_code: str, title: str, org: str, date: str) -> PdfInput:
    origin = report_source(info_code, title=title, org=org, date=date)
    if not all(value.strip() for value in (title, org, date)):
        raise ValueError("须提供研报标题、机构和发布日期")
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


DECLARATIONS = ((DATASET, Source("eastmoney_research", DATASET.id, "web", "raw",
                                 fetch, parser_id=PARSER.id)),)
PLANS = ()
