"""Eastmoney report discovery, PDF intake, and research dataset contracts."""

from dataclasses import asdict, dataclass
from datetime import date as Date, timedelta
from hashlib import sha256
import json
import os
from tempfile import NamedTemporaryFile
from pathlib import Path
import re
import sqlite3

import pandas as pd
import requests

from datahub.core.conn import database_path
from datahub.core.schema import REPORT_COLUMNS, REPORT_TABLES
from datahub.core.write import write_reports
from datahub.registration import BUSINESS_TARGET, Dataset, FetchResult, IntakeOptions, Parser, Source, SyncPlan


@dataclass(frozen=True)
class ReportSource:
    source: str
    info_code: str
    title: str
    org: str
    date: str
    url: str


@dataclass(frozen=True)
class PdfInput:
    payload: str | Path | bytes
    source: ReportSource | None = None


def original_directory(db: Path) -> Path:
    return Path(os.environ.get("DATAHUB_REPORT_DIR") or db.parent / "data" / f"{db.stem}-pdfs")


def _original(request: PdfInput) -> tuple[bytes, str, str]:
    if isinstance(request.payload, bytes):
        data = request.payload
    else:
        with Path(request.payload).open("rb") as pdf:
            data = pdf.read(MAX_PDF_BYTES + 1)
    if not data.startswith(b"%PDF-") or len(data) > MAX_PDF_BYTES:
        raise ValueError("PDF 文件头无效或超过 30 MiB")
    if request.source is not None and (not request.source.source.strip() or (request.source.source != "manual" and not request.source.info_code.strip())):
        raise ValueError("出处须提供 source 和 info_code")
    digest = sha256(data).hexdigest()
    return data, digest, f"{digest}.pdf"


def publish_pdf(directory: Path, filename: str, data: bytes) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    if path.exists():
        with path.open("rb") as pdf:
            actual = pdf.read(len(data) + 1)
        if len(actual) != len(data) or sha256(actual).hexdigest() != filename.removesuffix(".pdf"):
            raise ValueError(f"原件哈希不符：{path}")
        return path
    temporary = NamedTemporaryFile(dir=directory, delete=False)
    name = Path(temporary.name)
    try:
        with temporary:
            temporary.write(data)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(name, path)
    finally:
        name.unlink(missing_ok=True)
    return path


def _publish_original(db: Path, name: str, data: bytes) -> None:
    from datahub.pipeline import IntakeError

    try:
        publish_pdf(original_directory(db.resolve()), name, data)
    except (OSError, ValueError) as exc:
        raise IntakeError("write", str(exc)) from exc


def differences(con: sqlite3.Connection | None,
                frames: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    if con is None:
        return frames
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='report_original'").fetchone():
        return frames
    changes = frames.copy()
    originals = frames["report_original"]
    if not originals.empty:
        digest, path, size, _, origins = tuple(originals.iloc[0])
        previous = con.execute("SELECT relative_path, size_bytes, published_date, origins "
                               "FROM report_original WHERE sha256=?", (digest,)).fetchone()
        combined = {(row["source"], row["info_code"]): row
                    for row in json.loads(previous[3])} if previous else {}
        for row in json.loads(origins):
            key = row["source"], row["info_code"]
            combined[key] = {**row, **combined.get(key, {}),
                             **{field: value for field, value in row.items() if value}}
        entries = [combined[key] for key in sorted(combined)]
        date = min((row["date"] for row in entries if row["date"]), default=None)
        encoded = json.dumps(entries, ensure_ascii=False)
        values = (path, size, date, encoded)
        changes["report_original"] = (originals.iloc[:0] if previous and tuple(previous) == values
                                      else pd.DataFrame([(digest, *values)], columns=REPORT_COLUMNS["report_original"]))
    return changes


DATASET = Dataset("research", (BUSINESS_TARGET,), REPORT_TABLES, validate=lambda frames: frames,
                  differences=differences, write=write_reports, inputs=("raw",),
                  intake=IntakeOptions(("raw",)), daily_cutoff="none")


def original_input(content, db: Path | None = None):
    request = content if isinstance(content, PdfInput) else PdfInput(content)
    data, digest, name = _original(request)
    source = request.source or ReportSource("manual", digest, "", "", "", "")
    if not source.info_code:
        source = ReportSource(source.source, digest, source.title, source.org, source.date, source.url)
    frames = {"report_original": pd.DataFrame(
        [(digest, name, len(data), source.date or None, json.dumps([asdict(source)], ensure_ascii=False))],
        columns=REPORT_COLUMNS["report_original"])}

    if db is not None:
        _publish_original(db, name, data)
    return frames


PARSER = Parser("research_pdf", ("pdf",), DATASET.id, original_input, original_input)


SOURCE_NAME = "东方财富"
MAX_PDF_BYTES = 30 * 1024 * 1024


def report_source(info_code: str, *, title: str = "", org: str = "", date: str = "") -> ReportSource:
    if not re.fullmatch(r"AP[0-9]{8,24}", info_code):
        raise ValueError(f"无效的东方财富研报 ID：{info_code!r}")
    url = f"https://data.eastmoney.com/report/info/{info_code}.html"
    return ReportSource(SOURCE_NAME, info_code, title, org, date, url)


class PdfTooLarge(ValueError):
    pass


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


def fetch(start: str, end: str, table: str, *, info_code: str | None = None,
          max_pages: int | str = 30, dry_run: bool = False) -> pd.DataFrame | FetchResult:
    """Discover and download a complete inclusive publication window."""
    first, last = Date.fromisoformat(start), Date.fromisoformat(end)
    if first > last or table != DATASET.tables[0] or int(max_pages) < 1:
        raise ValueError("研报日期范围、目标表或分页上限无效")
    if info_code is not None:
        report_source(info_code)
    reports: dict[str, ReportSource] = {}
    page_size = 50
    segment_start = first
    while segment_start <= last:
        segment_end = min(segment_start + timedelta(days=6), last)
        for category in (0, 1, 2):
            for page in range(1, int(max_pages) + 1):
                params = {"industryCode": "*", "industry": "*", "pageNo": page,
                          "pageSize": page_size, "qType": category, "beginTime": segment_start.isoformat(), "endTime": segment_end.isoformat()}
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
                    if not segment_start <= published <= segment_end or (info_code is not None and code != info_code):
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
                raise ValueError(f"东方财富研报{segment_start} 至 {segment_end} 类别 {category} 超过分页上限，未完成日期窗口")
        segment_start = segment_end + timedelta(days=1)
    if info_code is not None and not reports:
        raise ValueError(f"指定研报 {info_code} 未出现在 {start} 至 {end} 的清单")
    rows = []
    originals: dict[str, bytes] = {}
    warnings = []
    for code, origin in reports.items():
        try:
            request = _download(origin)
            data, digest, name = _original(request)
        except PdfTooLarge as exc:
            warnings.append(f"{code}（{origin.date}）：{exc}")
            continue
        except Exception as exc:
            raise ValueError(f"研报 {code} 下载失败：{exc}") from exc
        rows.append((digest, name, len(data), origin.date or None,
                     json.dumps([asdict(origin)], ensure_ascii=False)))
        if not dry_run:
            originals.setdefault(name, data)
    db = database_path()
    for name, data in originals.items():
        _publish_original(db, name, data)
    batch = pd.DataFrame(rows, columns=REPORT_COLUMNS["report_original"])
    return FetchResult(batch, tuple(warnings)) if warnings else batch


def _write_original_batch(con: sqlite3.Connection, table: str, batch: pd.DataFrame) -> int:
    count = 0
    merged = {}
    for digest, name, size, day, origins in batch.itertuples(index=False, name=None):
        entries = json.loads(merged[digest][4]) if digest in merged else []
        entries.extend(json.loads(origins))
        entries.sort(key=lambda entry: (entry["source"], entry["info_code"]))
        day = min((entry["date"] for entry in entries if entry["date"]), default=None)
        merged[digest] = (digest, name, size, day, json.dumps(entries, ensure_ascii=False))
    for row in merged.values():
        frames = {"report_original": pd.DataFrame([row], columns=REPORT_COLUMNS["report_original"])}
        changes = differences(con, frames)
        if not changes[table].empty:
            count += write_reports(con, changes, refresh=False).get(table, 0)
    if count:
        from datahub.core.metadata_maintenance import update_report_metadata

        update_report_metadata(con)
    return count


ORIGINAL_DATASET = Dataset("report_original", (BUSINESS_TARGET,), ("report_original",),
                           validate=lambda frame: frame, inputs=("standard",),
                           write_table=_write_original_batch, daily_cutoff="none")


DECLARATIONS = ((ORIGINAL_DATASET, Source("eastmoney_research", ORIGINAL_DATASET.id, "web",
                                          "standard", fetch, accepts_dry_run=True)),)
PLANS = (SyncPlan("eastmoney_research", "documents", declares_unchanged=True, min_interval_days=0),)
