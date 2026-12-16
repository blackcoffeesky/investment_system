"""Provider-independent PDF publication, intake and original registration."""

from dataclasses import asdict, dataclass, replace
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


def source_fields(source: ReportSource) -> dict:
    data = asdict(source)
    data["authors"] = sorted({author.strip() for author in source.authors if author.strip()})
    data["concept_ids"] = sorted(set(source.concept_ids))
    optional = ("authors", "report_type", "concept_ids", "stock_code", "stock_name",
                "observed_at", "ontology_version")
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


def differences(con: sqlite3.Connection | None,
                frames: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    originals = frames["report_original"]
    if originals.empty or con is None:
        return frames
    exists = con.execute("SELECT 1 FROM sqlite_master WHERE name='report_original'").fetchone()
    grouped: dict = {}
    for digest, path, size, _, source_json in originals.itertuples(index=False, name=None):
        entries = grouped[digest][2] if digest in grouped else []
        entries.extend(json.loads(source_json))
        grouped[digest] = (path, size, entries)
    rows = []
    for digest, (path, size, candidates) in grouped.items():
        previous = (con.execute("SELECT relative_path, size_bytes, published_date, origins "
                                "FROM report_original WHERE sha256=?", (digest,)).fetchone()
                    if exists else None)
        combined = {(row["source"], row["info_code"]): row
                    for row in json.loads(previous[3])} if previous else {}
        # Sorting is stable: successive nonempty fields of the same origin win.
        for row in sorted(candidates, key=lambda entry: (entry["source"], entry["info_code"])):
            key = row["source"], row["info_code"]
            combined[key] = {**row, **combined.get(key, {}),
                             **{field: value for field, value in row.items() if value}}
        entries = [combined[key] for key in sorted(combined)]
        day = min((row["date"] for row in entries if row["date"]), default=None)
        values = (path, size, day, json.dumps(entries, ensure_ascii=False))
        if previous is None or tuple(previous) != values:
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
