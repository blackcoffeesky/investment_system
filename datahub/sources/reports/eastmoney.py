"""Eastmoney lists, report classification mapping and PDF transport."""

from dataclasses import replace
from datetime import date as Date, datetime, timedelta, timezone
from functools import cache
import re

import requests

from datahub.registration import FetchResult, Source, SyncPlan
from ontology import Ontology, load_ontology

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


def _policy_candidate(record: dict, category: int) -> Candidate:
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



# Exact provider labels, independent of the watchlist buckets.
_CONCEPT_LABELS = {
    "semiconductors": ("半导体",),
    "semiconductor_equipment": ("半导体设备",),
    "nonferrous": ("有色金属", "工业金属", "贵金属", "小金属", "能源金属"),
    "grid_equipment": ("电网设备", "输变电设备", "配电设备"),
    "energy_storage": ("储能",),
    "solar_equipment": ("光伏设备",),
    "banks": ("银行", "银行Ⅱ", "国有大型银行Ⅱ", "股份制银行Ⅱ", "城商行Ⅱ", "农商行Ⅱ"),
    "securities": ("证券", "证券Ⅱ"),
    "insurance": ("保险", "保险Ⅱ"),
    "electronics": ("电子", "其他电子Ⅱ", "消费电子", "电子元件", "电子化学品Ⅱ"),
    "computer": ("计算机", "IT服务Ⅱ", "计算机设备", "软件开发"),
    "communications": ("通信", "通信设备", "通信服务"),
    "power_equipment": ("电力设备", "电源设备", "其他电源设备Ⅱ"),
    "machinery_equipment": ("专用设备", "通用设备"),
    "nonbank_finance": ("非银金融", "多元金融"),
    "coal": ("煤炭", "煤炭开采"),
    "pharma": ("医药生物", "化学制药", "生物制品", "中药Ⅱ"),
    "automotive": ("汽车零部件", "乘用车"),
}
_CONCEPT_NAMES = {normalized(label): target for target, labels in _CONCEPT_LABELS.items() for label in labels}


def _validate_concept_targets(graph: Ontology) -> None:
    for target in _CONCEPT_LABELS:
        try:
            graph.get(target)
        except KeyError as exc:
            raise ValueError(f"东方财富研报映射配置指向不存在的 Ontology 节点：{target}") from exc


@cache
def _concept_graph() -> Ontology:
    graph = load_ontology()
    _validate_concept_targets(graph)
    return graph


_FIELD_CONFLICT = "来源行业字段冲突"
_CODE_CONFLICT = "来源代码与名称的标准概念不一致"
_SOURCE_CLASSIFICATION_CONFLICTS = {_FIELD_CONFLICT, _CODE_CONFLICT}


def _concept_id(candidate: Candidate) -> tuple[str | None, str]:
    if candidate.kind != "industry":
        return None, ""
    if candidate.issue:
        return None, _FIELD_CONFLICT
    known_label = _CODE_NAMES.get(candidate.industry_code, "")
    if known_label and candidate.industry_name:
        # The same policy bucket can contain different concept meanings.
        code_node = _CONCEPT_NAMES.get(normalized(known_label))
        name_node = _CONCEPT_NAMES.get(normalized(candidate.industry_name))
        if code_node != name_node:
            return None, _CODE_CONFLICT
    label = candidate.industry_name or known_label
    node = _CONCEPT_NAMES.get(normalized(label))
    return (node, "") if node else (None, "来源行业暂无可靠标准节点" if label else "来源缺少可识别的行业字段")


def _name(value: str) -> str:
    return value if value.casefold() not in {"", "-", "--", "none", "null", "nan", "暂无", "佚名"} else ""


def _authors(record: dict) -> tuple[str, ...]:
    structured = record.get("author")
    names = set()
    if isinstance(structured, list):
        for item in structured:
            if isinstance(item, str):
                name = _name(re.sub(r"^\d+\.", "", item.strip()).strip())
                if name:
                    names.add(name)
    if not names:
        names = {name for item in re.split(r"[,，、;；/]", _text(record, "researcher"))
                 if (name := _name(item.strip()))}
    return tuple(sorted(names))


def map_candidate(record: dict, category: int) -> Candidate:
    candidate = _policy_candidate(record, category)
    graph = _concept_graph()
    expected = _CATEGORIES.get(category)
    known_type = expected if (expected is not None and
                              _TYPES.get(candidate.provider_type) == expected == candidate.kind) else None
    security = _text(record, "stockCode")
    stock_code = security if known_type == "stock" and re.fullmatch(r"[0-9]{6}", security) else None
    concept, concept_issue = _concept_id(candidate)
    origin = replace(candidate.origin, authors=_authors(record), report_type=known_type,
                     stock_code=stock_code,
                     stock_name=(_name(_text(record, "stockName")) or None) if stock_code else None,
                     concept_ids=(concept,) if concept else (),
                     ontology_version=graph.version if concept else None,
                     classification_status="conflict" if concept_issue in _SOURCE_CLASSIFICATION_CONFLICTS else None)
    return replace(candidate, origin=origin, concept_issue=concept_issue)


_LIST_PAGE_SIZE = 50


class _MovingListing(ValueError):
    """Two otherwise valid pages describe different snapshots."""


def _page_counts(payload: object, page: int) -> tuple[int, int, list[dict]]:
    if not isinstance(payload, dict):
        raise ValueError("研报名单响应不是 JSON 对象")
    records = payload.get("data")
    if not isinstance(records, list):
        raise ValueError("研报名单响应缺少 data 列表")
    counts = []
    for key in ("hits", "TotalPage", "pageNo", "size"):
        value = payload.get(key)
        if type(value) is not int or value < 0:
            raise ValueError(f"研报名单分页字段 {key} 缺失或无效")
        counts.append(value)
    hits, pages, actual_page, size = counts
    if actual_page != page:
        raise ValueError(f"研报名单返回页码 {actual_page}，请求页码 {page}")
    if pages != (hits + _LIST_PAGE_SIZE - 1) // _LIST_PAGE_SIZE:
        raise ValueError(f"研报名单 hits={hits} 与 TotalPage={pages} 不一致")
    if size != len(records):
        raise ValueError(f"研报名单 size={size} 与 data 数量 {len(records)} 不一致")
    if not all(isinstance(record, dict) for record in records):
        raise ValueError("研报名单 data 存在非对象条目")
    return hits, pages, records


def _category_pages(first: Date, last: Date, category: int, limit: int) -> list[dict]:
    records: list[dict] = []
    seen: set[str] = set()
    declared: tuple[int, int] | None = None
    for page in range(1, limit + 1):
        params = {"industryCode": "*", "industry": "*", "pageNo": page,
                  "pageSize": _LIST_PAGE_SIZE, "qType": category, "beginTime": first.isoformat(),
                  "endTime": last.isoformat()}
        response = requests.get("https://reportapi.eastmoney.com/report/list", params=params,
                                headers={"User-Agent": "Mozilla/5.0"}, timeout=(10, 30))
        response.raise_for_status()
        hits, pages, items = _page_counts(response.json(), page)
        if declared is not None and declared != (hits, pages):
            raise _MovingListing(f"研报名单计数在分页时变化：{declared} → {(hits, pages)}")
        declared = hits, pages
        if pages > limit:
            raise ValueError(f"超过分页上限 {limit}（声明 {pages} 页），未完成日期窗口")
        expected = min(_LIST_PAGE_SIZE, max(0, hits - (page - 1) * _LIST_PAGE_SIZE))
        if len(items) != expected:
            raise ValueError(f"研报名单第 {page} 页应有 {expected} 条，实得 {len(items)} 条")
        for record in items:
            code = record.get("infoCode")
            published = record.get("publishDate")
            if not isinstance(code, str) or not re.fullmatch(r"AP[0-9]{8,24}", code):
                raise ValueError("研报名单缺少有效 infoCode")
            if not isinstance(published, str):
                raise ValueError("研报名单缺少有效 publishDate")
            Date.fromisoformat(published[:10])
            if code in seen:
                raise _MovingListing(f"研报名单同栏目重复 infoCode：{code}")
            seen.add(code)
            records.append(record)
        if page >= pages:
            return records
    raise AssertionError("已验证的总页数不应超过分页上限")


def _read_category(first: Date, last: Date, category: int, limit: int) -> list[dict]:
    for attempt in range(2):
        try:
            return _category_pages(first, last, category, limit)
        except _MovingListing as exc:
            if attempt == 0:
                continue  # Never mix old and new pages after a count drift or duplicate.
            raise ValueError(f"{first} 至 {last} 类别 {category} 重读仍不完整：{exc}") from exc
        except ValueError as exc:
            raise ValueError(f"{first} 至 {last} 类别 {category}：{exc}") from exc
    raise AssertionError("研报名单重读次数失控")


def discover(start: str, end: str, *, info_code: str | None = None,
             max_pages: int | str = 30) -> list[Candidate]:
    first, last = Date.fromisoformat(start), Date.fromisoformat(end)
    limit = int(max_pages)
    if first > last or limit < 1:
        raise ValueError("研报日期范围或分页上限无效")
    if info_code is not None:
        report_source(info_code)
    candidates: list[Candidate] = []
    segment_start = first
    while segment_start <= last:
        segment_end = min(segment_start + timedelta(days=6), last)
        for category in _CATEGORIES:
            # Check the raw provider window before local date and targeted-ID selection.
            for record in _read_category(segment_start, segment_end, category, limit):
                published = Date.fromisoformat(record["publishDate"][:10])
                if segment_start <= published <= segment_end and (info_code is None or record["infoCode"] == info_code):
                    candidates.append(map_candidate(record, category))
        segment_start = segment_end + timedelta(days=1)
    if info_code is not None and not candidates:
        raise ValueError(f"指定研报 {info_code} 未出现在 {start} 至 {end} 的清单")
    return candidates


def fetch(start: str, end: str, table: str, *, info_code: str | None = None,
          max_pages: int | str = 30, dry_run: bool = False) -> FetchResult:
    """Discover all candidates, then use the shared selection and publication workflow."""
    if table != ORIGINAL_DATASET.tables[0]:
        raise ValueError("研报目标表无效")
    policy = load_policy()
    candidates = discover(start, end, info_code=info_code, max_pages=max_pages)
    if candidates and not dry_run:
        # Completion of a verified live listing proves an observation, not publication time.
        observed = datetime.now(timezone.utc).isoformat()
        candidates = [replace(candidate, origin=replace(candidate.origin, observed_at=observed))
                      for candidate in candidates]
    return execute(candidates, policy, _download, dry_run=dry_run)


DECLARATIONS = ((ORIGINAL_DATASET, Source("eastmoney_research", ORIGINAL_DATASET.id, "web",
                                          "standard", fetch, accepts_dry_run=True)),)
PLANS = (SyncPlan("eastmoney_research", "documents", declares_unchanged=True, min_interval_days=0),)
