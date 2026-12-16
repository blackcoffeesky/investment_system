"""Source-first report index. PDF identity is separate from the source report."""

from contextlib import closing
from datetime import date, datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import unicodedata


INDEX_VERSION = "source-index-2"
_TABLE = """CREATE TABLE IF NOT EXISTS report_index (
    index_id INTEGER PRIMARY KEY,
    report_id TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    source TEXT NOT NULL,
    info_code TEXT,
    metadata_sha256 TEXT NOT NULL,
    snapshot_sha256 TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    available_at TEXT,
    record TEXT NOT NULL
)"""
_LOOKUP = """CREATE INDEX IF NOT EXISTS report_index_lookup ON report_index
    (report_id, sha256, observed_at, index_id)"""
_ASOF = """CREATE INDEX IF NOT EXISTS report_index_asof ON report_index
    (report_id, observed_at, index_id)"""
_FIELDS = ("source", "info_code", "title", "org", "date", "url", "authors", "report_type",
           "concept_ids", "ontology_version", "stock_code", "stock_name", "observed_at",
           "classification_status")
_SETS = {"authors", "concept_ids"}


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                             allow_nan=False).encode("utf8")).hexdigest()


def utc_time(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("index observation time must specify a timezone")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _value(value):
    if not isinstance(value, str):
        return None
    normalized = unicodedata.normalize("NFC", value).strip()
    return None if normalized.casefold() in {"", "none", "null", "nan"} else normalized


def _date_info(text):
    if not text:
        return None, None
    try:
        if re.fullmatch(r"\d{4}-\d\d-\d\d", text):
            return date.fromisoformat(text).isoformat(), "day"
        match = re.fullmatch(
            r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d(?::(?P<seconds>\d\d)(?P<fraction>\.\d{1,6})?)?(?:Z|[+-]\d\d:\d\d)?",
            text,
        )
        if not match:
            return None, None
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        precision = "subsecond" if match["fraction"] else "second" if match["seconds"] else "minute"
        return dt.date().isoformat(), precision
    except ValueError:
        return None, None


def _source_value(key, value):
    if key in _SETS:
        if not isinstance(value, (tuple, list)):
            return None
        entries = {clean for item in value if (clean := _value(item)) is not None}
        return tuple(sorted(entries)) or None
    value = _value(value)
    if key == "report_type" and value == "unknown":
        return None
    if key == "observed_at" and value:
        try:
            return utc_time(datetime.fromisoformat(value.replace("Z", "+00:00")))
        except ValueError:
            return None
    return value


def _origins(original):
    raw = original.get("origins") or []
    if not isinstance(raw, list):
        raise ValueError("public report origins must be a list")
    return [{key: _source_value(key, origin.get(key)) for key in _FIELDS}
            for origin in raw if isinstance(origin, dict)] or [{key: None for key in _FIELDS}]


def _effective_concepts(origins, conflicts):
    # Treat each direct set and the version used to assign it as one observation.
    pairs = {(row["concept_ids"], row["ontology_version"]) for row in origins
             if row["concept_ids"] or row["ontology_version"]}
    if any(row["classification_status"] == "conflict" for row in origins):
        conflicts.append("source_concept_ids")
        return [], None
    if len(pairs) == 1:
        concepts, version = next(iter(pairs))
        if concepts and version:
            return list(concepts), version
    if pairs:
        conflicts.append("source_concept_ids")
    return [], None


def prepare(originals, *, documents=None, parser_version=None):
    """Normalize and coalesce duplicate public-port rows, without touching document bytes."""
    groups: dict = {}
    for original in originals:
        digest = original["sha256"]
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("invalid original SHA-256")
        for origin in _origins(original):
            source = origin["source"] or "unattributed"
            code = origin["info_code"]
            # Sources without a report ID must not collide across different files.
            rid = _digest([source, "id", code] if code else [source, "sha256", digest])
            groups.setdefault((rid, digest, source, code), {})[_digest(origin)] = origin
    result = []
    heads: dict = {}
    for (rid, digest, source, code), variants in sorted(groups.items(), key=lambda x: x[0][:2]):
        # A sparse duplicate cannot add a revision when another observation includes
        # all its known fields. Preserve genuinely conflicting variants.
        candidates = [variants[k] for k in sorted(variants)]
        origins = [row for row in candidates if not any(
            richer is not row and all(v is None or richer[k] == v for k, v in row.items())
            for richer in candidates
        )]
        values = {}
        conflicts = []
        for field in _FIELDS[2:]:
            if field in {"concept_ids", "ontology_version", "classification_status"}:
                continue
            found = {entry[field] for entry in origins if entry[field] is not None}
            values[field] = next(iter(found)) if len(found) == 1 else None
            if len(found) > 1:
                conflicts.append("source_observed_at" if field == "observed_at" else field)
        day, precision = _date_info(values["date"])
        concepts, version = _effective_concepts(origins, conflicts)
        if digest not in heads:
            heads[digest] = (
                documents.head(digest, parser_id="text_analysis.layout", parser_version=parser_version)
                if documents is not None and parser_version is not None else None
            )
        field_basis = {k: {"kind": "source_field", "field": k} for k, v in values.items()
                       if v is not None and k != "observed_at"}
        if values["observed_at"] is not None:
            field_basis["source_observed_at"] = {"kind": "source_field", "field": "observed_at"}
        if concepts:
            field_basis["source_concept_ids"] = {"kind": "source_field", "field": "concept_ids"}
            field_basis["source_ontology_version"] = {"kind": "source_field", "field": "ontology_version"}
        metadata_sha = _digest(origins)
        row = dict(
            report_id=rid, sha256=digest, source=source, info_code=code, metadata_sha256=metadata_sha,
            title=values["title"], org=values["org"], url=values["url"],
            published_raw=values["date"], published_date=day, published_precision=precision,
            available_at=None, availability_basis=None, report_type=values["report_type"],
            source_concept_ids=concepts, source_ontology_version=version,
            authors=list(values["authors"] or ()), stock_code=values["stock_code"],
            stock_name=values["stock_name"], source_observed_at=values["observed_at"],
            parse=heads[digest], parse_version_requested=parser_version, rules=INDEX_VERSION,
            source_snapshot=origins, field_basis=field_basis, conflicts=sorted(conflicts),
        )
        row["snapshot_sha256"] = _digest({k: v for k, v in row.items() if k != "parse_version_requested"})
        result.append(row)
    return result


def refresh(db: Path, port, *, documents=None, parser_version=None, observed_at=None):
    """Append changed observations from the public port. No DocumentStore writes."""
    originals = port.list_report_originals()
    moment = utc_time(observed_at if observed_at is not None else datetime.now(timezone.utc))
    prepared = prepare(originals, documents=documents, parser_version=parser_version)
    inserted = 0
    with closing(sqlite3.connect(db, timeout=30)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        con.execute(_TABLE)
        con.execute(_LOOKUP)
        con.execute(_ASOF)
        for row in prepared:
            record = con.execute(
                """SELECT snapshot_sha256, observed_at FROM report_index
                   WHERE report_id=? AND sha256=? ORDER BY observed_at DESC,index_id DESC LIMIT 1""",
                (row["report_id"], row["sha256"]),
            ).fetchone()
            if record and record[0] == row["snapshot_sha256"]:
                continue
            latest = con.execute(
                "SELECT MAX(observed_at) FROM report_index WHERE report_id=?", (row["report_id"],)
            ).fetchone()[0]
            if latest and latest > moment:
                raise ValueError("source observation cannot predate the indexed history")
            payload = dict(row, observed_at=moment, observation_basis="local_index_scan")
            con.execute(
                """INSERT INTO report_index(report_id,sha256,source,info_code,metadata_sha256,
                   snapshot_sha256,observed_at,available_at,record) VALUES(?,?,?,?,?,?,?,?,?)""",
                (*[payload[k] for k in ("report_id", "sha256", "source", "info_code", "metadata_sha256",
                    "snapshot_sha256", "observed_at", "available_at")], json.dumps(payload, ensure_ascii=False)),
            )
            inserted += 1
        totals = con.execute(
            "SELECT COUNT(DISTINCT sha256),COUNT(DISTINCT report_id),COUNT(*) FROM report_index"
        ).fetchone()
    return dict(originals=totals[0], logical_reports=totals[1], snapshots=totals[2], appended=inserted)


def listing(db: Path, *, report_id=None, sha=None, as_of=None, history=False):
    """Read observations at or before an explicit observation cutoff, not a publication date."""
    conditions, args = [], []
    for name, value in (("report_id", report_id), ("sha256", sha)):
        if value is not None:
            conditions.append(f"{name}=?")
            args.append(value)
    if as_of is not None:
        conditions.append("observed_at<=?")
        args.append(utc_time(as_of))
    if not db.is_file():
        return []
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='report_index'").fetchone():
            return []
        records = con.execute(
            "SELECT index_id,record FROM report_index"+where+" ORDER BY observed_at DESC,index_id DESC", args
        ).fetchall()
    output = []
    seen = set()
    for index_id, raw in records:
        row = json.loads(raw)
        if not history and row["report_id"] in seen:
            continue
        seen.add(row["report_id"])
        output.append(dict(row, index_id=index_id))
    return output
