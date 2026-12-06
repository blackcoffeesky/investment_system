"""Fetch an explicitly identified Eastmoney report PDF."""
from datetime import date as Date
from functools import partial
import re

from datetime import date as Date
from functools import partial
import requests

from datahub.registration import Source, SyncItem, SyncPlan
from datahub.sources.manual.research import DATASET, PARSER, PdfInput, ReportSource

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
