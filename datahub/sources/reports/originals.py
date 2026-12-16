"""Provider-independent PDF publication, intake and original registration."""

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from tempfile import NamedTemporaryFile
from pathlib import Path
import sqlite3
from typing import Literal

import pandas as pd

from datahub.core.schema import REPORT_COLUMNS, REPORT_TABLES
from datahub.core.write import write_reports
from datahub.registration import BUSINESS_TARGET, Dataset, IntakeOptions, Parser


MAX_PDF_BYTES = 30 * 1024 * 1024


class PdfTooLarge(ValueError):
    pass


ReportType = Literal["stock", "ipo", "industry", "macro", "strategy", "market",
                     "fixed_income", "commodity", "quant", "other", "unknown"]


@dataclass(frozen=True)
class ReportSource:
    source: str
    info_code: str
    title: str
    org: str
    date: str
    url: str
    authors: tuple[str, ...] = ()
    report_type: ReportType | None = None
    concept_ids: tuple[str, ...] = ()
    stock_code: str | None = None
    stock_name: str | None = None
    observed_at: str | None = None
    ontology_version: str | None = None


def _source_sets(entry: dict) -> dict:
    result = dict(entry)
    for key in ("authors", "concept_ids"):
        if result.get(key):
            result[key] = sorted({value.strip() for value in result[key] if value.strip()})
        if not result.get(key):
            result.pop(key, None)
    return result


def source_fields(source: ReportSource) -> dict:
    """Serialize known source fields; absent extensions are unknown on read."""
    data = _source_sets(asdict(source))
    optional = ("authors", "report_type", "concept_ids", "stock_code", "stock_name",
                "observed_at", "ontology_version")
    if bool(source.concept_ids) != bool(source.ontology_version):
        raise ValueError("研报直接概念和 Ontology 版本必须一起提供")
    if source.observed_at:
        instant = datetime.fromisoformat(source.observed_at)
        if instant.tzinfo is None:
            raise ValueError("研报观察时间须包含时区")
        data["observed_at"] = instant.astimezone(timezone.utc).isoformat()
    return {key: value for key, value in data.items() if key not in optional or value}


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


def publish_pdf(directory: Path, filename: str, data: bytes) -> bool:
    """True if written; False if the existing file was verified and reused."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    if path.exists():
        with path.open("rb") as pdf:
            actual = pdf.read(len(data) + 1)
        if len(actual) != len(data) or sha256(actual).hexdigest() != filename.removesuffix(".pdf"):
            raise ValueError(f"原件哈希不符：{path}")
        return False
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
    return True


def _publish_original(db: Path, name: str, data: bytes) -> bool:
    from datahub.pipeline import IntakeError

    try:
        return publish_pdf(original_directory(db.resolve()), name, data)
    except (OSError, ValueError) as exc:
        raise IntakeError("write", str(exc)) from exc


def _merge_source(previous: dict | None, incoming: dict, *, registered: bool) -> dict:
    incoming = _source_sets(incoming)
    old = previous or {}
    fields = dict(incoming)
    for key in ("observed_at", "concept_ids", "ontology_version"):
        fields.pop(key, None)
    merged = {**fields, **old, **{key: value for key, value in fields.items() if value}}

    # A legacy registration proves an earlier observation existed, not when.
    if registered or "observed_at" in old:
        if not old.get("observed_at"):
            merged.pop("observed_at", None)
    elif incoming.get("observed_at"):
        merged["observed_at"] = incoming["observed_at"]

    # An unchanged direct assignment retains the graph that originally stamped it.
    concepts = incoming.get("concept_ids")
    if concepts and concepts != old.get("concept_ids"):
        merged["concept_ids"] = concepts
        merged["ontology_version"] = incoming["ontology_version"]

    kind = incoming.get("report_type")
    if old.get("report_type") and kind and kind != old["report_type"]:
        if not concepts:
            merged.pop("concept_ids", None)
            merged.pop("ontology_version", None)
        if not incoming.get("stock_code"):
            merged.pop("stock_code", None)
            merged.pop("stock_name", None)
    if incoming.get("stock_code") and incoming["stock_code"] != old.get("stock_code"):
        if not incoming.get("stock_name"):
            merged.pop("stock_name", None)
    return merged


def differences(con: sqlite3.Connection | None,
                frames: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    originals = frames["report_original"]
    if originals.empty:
        return frames
    exists = con is not None and con.execute("SELECT 1 FROM sqlite_master WHERE name='report_original'").fetchone()
    grouped: dict = {}
    for digest, path, size, _, source_json in originals.itertuples(index=False, name=None):
        entries = grouped[digest][2] if digest in grouped else []
        entries.extend(json.loads(source_json))
        grouped[digest] = (path, size, entries)
    rows = []
    for digest, (path, size, candidates) in grouped.items():
        previous = (con.execute("SELECT relative_path, size_bytes, published_date, origins "
                                "FROM report_original WHERE sha256=?", (digest,)).fetchone()
                    if con is not None and exists else None)
        prior = {(row["source"], row["info_code"]): _source_sets(row)
                 for row in json.loads(previous[3])} if previous else {}
        combined = dict(prior)
        for row in candidates:
            key = row["source"], row["info_code"]
            combined[key] = _merge_source(combined.get(key), row, registered=key in prior)
        entries = [combined[key] for key in sorted(combined)]
        day = min((row["date"] for row in entries if row["date"]), default=None)
        values = (path, size, day, json.dumps(entries, ensure_ascii=False))
        # Compare JSON values, not property/list ordering or whitespace.
        if previous is None or tuple(previous[:3]) != values[:3] or prior != combined:
            rows.append((digest, *values))
    return {**frames, "report_original": (
        pd.DataFrame(rows, columns=REPORT_COLUMNS["report_original"]) if rows else originals.iloc[:0]
    )}


DATASET = Dataset("research", (BUSINESS_TARGET,), REPORT_TABLES, validate=lambda frames: frames,
                  differences=differences, write=write_reports, inputs=("raw",),
                  intake=IntakeOptions(("raw",)))


def original_input(content, db: Path | None = None):
    request = content if isinstance(content, PdfInput) else PdfInput(content)
    data, digest, name = _original(request)
    source = request.source or ReportSource("manual", digest, "", "", "", "")
    if not source.info_code:
        source = replace(source, info_code=digest)
    frames = {"report_original": pd.DataFrame(
        [(digest, name, len(data), source.date or None, json.dumps([source_fields(source)], ensure_ascii=False))],
        columns=REPORT_COLUMNS["report_original"])}

    if db is not None:
        _publish_original(db, name, data)
    return frames


PARSER = Parser("research_pdf", ("pdf",), DATASET.id, original_input, original_input)


def _write_original_batch(con: sqlite3.Connection, table: str, batch: pd.DataFrame) -> int:
    return write_reports(con, {table: batch}).get(table, 0)


ORIGINAL_DATASET = Dataset("report_original", (BUSINESS_TARGET,), ("report_original",),
                           validate=lambda frame: frame, inputs=("standard",),
                           write_table=_write_original_batch, differences=differences,
                           difference_modes=("daily",))
