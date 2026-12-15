"""Eastmoney lists, report classification mapping and PDF transport."""

from datetime import date as Date, timedelta
import re

import pandas as pd
import requests

from datahub.registration import FetchResult, Source, SyncPlan

from .originals import MAX_PDF_BYTES, ORIGINAL_DATASET, PdfInput, PdfTooLarge, ReportSource
from .policy import Candidate, Kind, load_policy, normalized
from .workflow import execute

SOURCE_NAME = "东方财富"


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
            if len(payload) >= 5 and not payload.startswith(b"%PDF-"):
                raise ValueError("下载响应不是 PDF")
            if len(payload) > MAX_PDF_BYTES:
                raise PdfTooLarge("研报 PDF 超过 30 MiB")
    if not payload.startswith(b"%PDF-"):
        raise ValueError("下载响应不是 PDF")
    return PdfInput(bytes(payload), origin)



# Exact Eastmoney industry labels and observed (industryCode, industryName) pairs.
# These are provider translations, not the watchlist. Do not use emIndustryCode or
# indvInduCode here: those fields belong to different namespaces.
_ALIASES = {
    "semiconductors": ("半导体", "半导体设备"),
    "nonferrous": ("有色金属", "工业金属", "贵金属", "小金属", "能源金属", "金属新材料"),
    "grid_equipment": ("电网设备", "输变电设备", "配电设备"),
    "storage": ("储能", "储能设备"),
    "renewable_power": ("绿色电力", "新能源发电", "风电设备", "光伏设备"),
    "banks": ("银行", "银行Ⅱ", "国有大型银行Ⅱ", "股份制银行Ⅱ", "城商行Ⅱ", "农商行Ⅱ"),
    "securities": ("证券", "证券Ⅱ"),
    "insurance": ("保险", "保险Ⅱ"),
    "electronics": ("电子", "其他电子Ⅱ", "消费电子", "电子元件", "电子化学品Ⅱ"),
    "computer": ("计算机", "IT服务Ⅱ", "计算机设备", "软件开发"),
    "communications": ("通信", "通信设备", "通信服务"),
    "utilities": ("电力", "公用事业", "公用事业Ⅱ"),
    "power_equipment": ("电力设备", "电源设备", "其他电源设备Ⅱ", "电池"),
    "special_equipment": ("专用设备", "通用设备"),
    "diversified_financials": ("非银金融", "多元金融"),
    "coal": ("煤炭", "煤炭开采"),
    "pharma": ("医药生物", "化学制药", "生物制品", "中药Ⅱ", "医疗器械", "医疗服务"),
    "media": ("传媒", "数字媒体", "游戏Ⅱ"),
    "consumer": ("服装家纺", "家居用品", "互联网电商", "饮料乳品", "旅游及景区", "白酒Ⅱ", "非白酒"),
    "agriculture": ("养殖业", "农业综合Ⅱ"),
    "transport": ("物流", "航空机场"),
    "construction": ("基础建设",),
    "real_estate": ("房地产开发",),
    "automotive": ("汽车零部件", "乘用车"),
    "chemicals": ("化学制品",),
}
_NAMES = {normalized(label): key for key, names in _ALIASES.items() for label in names}
_CODE_NAMES = {
    "1031": "光伏设备", "1033": "电池", "1036": "半导体", "1037": "消费电子",
    "1044": "生物制品", "1046": "游戏Ⅱ", "1221": "数字媒体", "1223": "其他电子Ⅱ",
    "1225": "服装家纺", "1238": "IT服务Ⅱ", "1247": "基础建设", "1250": "煤炭开采",
    "1257": "农业综合Ⅱ", "1259": "养殖业", "1268": "互联网电商",
    "1272": "旅游及景区", "1277": "白酒Ⅱ", "1279": "非白酒", "1282": "饮料乳品",
    "1287": "工业金属", "420": "航空机场", "422": "物流", "428": "电力",
    "440": "家居用品", "448": "通信设备", "451": "房地产开发", "465": "化学制药",
    "473": "证券Ⅱ", "475": "银行Ⅱ", "481": "汽车零部件", "538": "化学制品",
    "545": "通用设备", "910": "专用设备",
}
_CODES = {code: _NAMES[normalized(label)] for code, label in _CODE_NAMES.items()}
_TYPES: dict[str, Kind] = {"2": "stock", "3": "industry", "4": "market"}
_CATEGORIES: dict[int, Kind] = {0: "stock", 1: "industry", 2: "market"}


def _text(record: dict, key: str) -> str:
    value = record.get(key)
    return str(value).strip() if isinstance(value, (str, int)) and not isinstance(value, bool) else ""


def map_candidate(record: dict, category: int) -> Candidate:
    raw_type = _text(record, "reportType")
    industry_code = _text(record, "industryCode")
    industry_name = _text(record, "industryName")
    origin = report_source(record["infoCode"], title=_text(record, "title"),
                           org=_text(record, "orgSName") or _text(record, "orgName"),
                           date=Date.fromisoformat(record["publishDate"][:10]).isoformat())
    common = dict(industry_code=industry_code, industry_name=industry_name,
                  provider_type=raw_type, column=_text(record, "column"))
    kind = _TYPES.get(raw_type, "unknown")
    if category == 0 or kind == "stock" or _text(record, "stockCode"):
        return Candidate(origin, "stock", **common)
    if kind == "unknown" or kind != _CATEGORIES.get(category):
        return Candidate(origin, "unknown", issue="来源报告类型缺失或与栏目冲突", **common)
    if kind != "industry":
        return Candidate(origin, kind, **common)
    by_code = _CODES.get(industry_code, "")
    by_name = _NAMES.get(normalized(industry_name), "")
    if by_code and industry_name and by_code != by_name:
        return Candidate(origin, kind, issue="东方财富行业代码与名称不一致或名称未识别", **common)
    return Candidate(origin, kind, industry=by_code or by_name, **common)


def discover(start: str, end: str, *, info_code: str | None = None,
             max_pages: int | str = 30) -> list[Candidate]:
    first, last = Date.fromisoformat(start), Date.fromisoformat(end)
    limit = int(max_pages)
    if first > last or limit < 1:
        raise ValueError("研报日期范围或分页上限无效")
    if info_code is not None:
        report_source(info_code)
    candidates: list[Candidate] = []
    page_size = 50
    segment_start = first
    while segment_start <= last:
        segment_end = min(segment_start + timedelta(days=6), last)
        for category in _CATEGORIES:
            for page in range(1, limit + 1):
                params = {"industryCode": "*", "industry": "*", "pageNo": page,
                          "pageSize": page_size, "qType": category, "beginTime": segment_start.isoformat(),
                          "endTime": segment_end.isoformat()}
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
                    if segment_start <= published <= segment_end and (info_code is None or code == info_code):
                        candidates.append(map_candidate(record, category))
                raw_pages = payload.get("TotalPage", payload.get("totalPage"))
                pages = int(raw_pages) if raw_pages is not None else None
                if not records and pages is not None and page < pages:
                    raise ValueError("东方财富研报清单在分页结束前返回空页")
                if not records or (pages is not None and page >= pages) or (
                    pages is None and len(records) < page_size
                ):
                    break
            else:
                raise ValueError(f"东方财富研报{segment_start} 至 {segment_end} 类别 {category} 超过分页上限，未完成日期窗口")
        segment_start = segment_end + timedelta(days=1)
    if info_code is not None and not candidates:
        raise ValueError(f"指定研报 {info_code} 未出现在 {start} 至 {end} 的清单")
    return candidates


def fetch(start: str, end: str, table: str, *, info_code: str | None = None,
          max_pages: int | str = 30, dry_run: bool = False) -> pd.DataFrame | FetchResult:
    """Discover all candidates, then use the shared selection and publication workflow."""
    if table != ORIGINAL_DATASET.tables[0]:
        raise ValueError("研报目标表无效")
    policy = load_policy()
    candidates = discover(start, end, info_code=info_code, max_pages=max_pages)
    return execute(candidates, policy, _download, dry_run=dry_run)


DECLARATIONS = ((ORIGINAL_DATASET, Source("eastmoney_research", ORIGINAL_DATASET.id, "web",
                                          "standard", fetch, accepts_dry_run=True)),)
PLANS = (SyncPlan("eastmoney_research", "documents", declares_unchanged=True, min_interval_days=0),)
