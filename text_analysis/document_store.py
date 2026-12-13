"""Immutable, versioned SQLite snapshots of structured PDF pages."""

from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3

from .parsers.layout import reading_text

_FORMAT_VERSION = 1
_PAGE_FIELDS = ("blocks", "lines", "ocr", "errors", "regions")
_DOCUMENT_DDL = """
CREATE TABLE IF NOT EXISTS document_parse (
    sha256 TEXT NOT NULL, parser_id TEXT NOT NULL, parser_version TEXT NOT NULL,
    format_version INTEGER NOT NULL, config_json TEXT NOT NULL, config_sha256 TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL, page_count INTEGER NOT NULL CHECK(page_count > 0),
    state TEXT NOT NULL CHECK(state IN ('complete','partial')),
    created_at_utc TEXT NOT NULL, stats_json TEXT NOT NULL, errors_json TEXT NOT NULL,
    PRIMARY KEY (sha256, parser_id, parser_version)
)
"""
_PAGE_DDL = """
CREATE TABLE IF NOT EXISTS document_page (
    sha256 TEXT NOT NULL, parser_id TEXT NOT NULL, parser_version TEXT NOT NULL,
    page_number INTEGER NOT NULL CHECK(page_number > 0),
    width_pt REAL, height_pt REAL, rotation INTEGER,
    status TEXT NOT NULL CHECK(status IN ('text','no_text','partial','failed')),
    native_text TEXT NOT NULL, reading_text TEXT NOT NULL, payload_json TEXT NOT NULL,
    PRIMARY KEY (sha256, parser_id, parser_version, page_number),
    FOREIGN KEY (sha256, parser_id, parser_version)
        REFERENCES document_parse (sha256, parser_id, parser_version)
)
"""
_WHERE = "sha256=? AND parser_id=? AND parser_version=?"


def _json(data):
    return json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _hash(data):
    return sha256(_json(data).encode("utf-8")).hexdigest()


def _key(digest, parser_id, version):
    if (
        not re.fullmatch(r"[0-9a-f]{64}", digest)
        or not parser_id.strip()
        or not version.strip()
    ):
        raise ValueError("invalid document identity")
    return digest, parser_id, version


def _prepare(document, config):
    identity = _key(
        document["sha256"], document["parser_id"], document["parser_version"]
    )
    if not config or "dev" in identity[2].lower():
        raise ValueError("persistence requires a frozen version and its configuration")
    if document.get("images"):
        raise ValueError("published image evidence requires the atomic image writer")
    pages = document["pages"]
    if not pages or [p["page_number"] for p in pages] != list(range(1, len(pages) + 1)):
        raise ValueError("expected all physical pages in order")
    rows = []
    errors = {}
    for p in pages:
        number = p["page_number"]
        blocks = p["blocks"]
        if [b["order"] for b in blocks] != list(range(1, len(blocks) + 1)):
            raise ValueError(f"P{number}: invalid reading order")
        for block in blocks:
            if block.get("evidence_id") or block.get("review_image", {}).get(
                "evidence_id"
            ):
                raise ValueError(
                    "published image evidence requires the atomic image writer"
                )
        status = p["status"]
        if status not in {"text", "no_text", "partial", "failed"}:
            raise ValueError(f"P{number}: invalid status")
        width, height, rotation = (p.get(k) for k in ("width", "height", "rotation"))
        if status != "failed" and (
            not width
            or not height
            or width < 0
            or height < 0
            or rotation not in {0, 90, 180, 270}
        ):
            raise ValueError(f"P{number}: missing or invalid page geometry")
        if p.get("errors"):
            errors[str(number)] = p["errors"]
            if status not in {"partial", "failed"}:
                raise ValueError(f"P{number}: errors require a diagnostic state")
        payload = {k: p[k] for k in _PAGE_FIELDS if k in p}
        native = p.get("native_text")
        if native is None and status != "failed":
            raise ValueError(f"P{number}: missing original native text")
        rows.append(
            (
                number,
                width,
                height,
                rotation,
                status,
                native or "",
                reading_text(p),
                _json(payload),
            )
        )
    incomplete = sum(row[4] in {"partial", "failed"} for row in rows)
    return identity, rows, errors, incomplete


class DocumentStore:
    """Explicitly bound text-analysis database. Queries require the exact version."""

    def __init__(self, db: Path):
        self.db = Path(db).resolve()

    def _connect(self):
        return sqlite3.connect(self.db, timeout=30, isolation_level=None)

    def save(self, document: dict, config: dict) -> bool:
        """Store pages atomically. Return False on an identical retry."""
        identity, rows, errors, incomplete = _prepare(document, config)
        config_json = _json(config)
        cfg_hash = sha256(config_json.encode("utf8")).hexdigest()
        payload_hash = _hash([_FORMAT_VERSION, rows])
        self.db.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as con:
            con.execute("PRAGMA foreign_keys=ON")
            con.execute("BEGIN IMMEDIATE")
            try:
                con.execute(_DOCUMENT_DDL)
                con.execute(_PAGE_DDL)
                conflict = con.execute(
                    """SELECT 1 FROM document_parse WHERE parser_id=? AND parser_version=?
                       AND config_sha256<>? LIMIT 1""",
                    (*identity[1:], cfg_hash),
                ).fetchone()
                if conflict:
                    raise ValueError(
                        "parser version already bound to a different configuration"
                    )
                old = con.execute(
                    f"SELECT config_sha256,payload_sha256,state FROM document_parse WHERE {_WHERE}",
                    identity,
                ).fetchone()
                state = "partial" if incomplete else "complete"
                if old:
                    if old[:2] == (cfg_hash, payload_hash):
                        con.rollback()
                        return False
                    if old[0] != cfg_hash or old[2] != "partial" or state != "complete":
                        raise ValueError(
                            "existing parse identity conflicts with this result"
                        )
                    con.execute(f"DELETE FROM document_page WHERE {_WHERE}", identity)
                    con.execute(f"DELETE FROM document_parse WHERE {_WHERE}", identity)
                con.execute(
                    "INSERT INTO document_parse VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        *identity,
                        _FORMAT_VERSION,
                        config_json,
                        cfg_hash,
                        payload_hash,
                        len(rows),
                        state,
                        datetime.now(timezone.utc).isoformat(),
                        _json({"incomplete_pages": incomplete}),
                        _json(errors),
                    ),
                )
                con.executemany(
                    "INSERT INTO document_page VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    [(*identity, *row) for row in rows],
                )
                con.commit()
            except BaseException:
                con.rollback()
                raise
        return True

    def query(
        self,
        digest: str,
        *,
        parser_id: str,
        parser_version: str,
        page: int | None = None,
        diagnostic: bool = False,
    ) -> dict | None:
        """Return an exact-version snapshot. A partial version requires diagnostic access."""
        identity = _key(digest, parser_id, parser_version)
        if page is not None and page < 1:
            raise ValueError("physical page numbering starts at 1")
        if not self.db.is_file():
            return None
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as con:
            con.row_factory = sqlite3.Row
            con.execute("BEGIN")
            if not con.execute(
                "SELECT 1 FROM sqlite_master WHERE name='document_parse'"
            ).fetchone():
                return None
            row = con.execute(
                f"SELECT * FROM document_parse WHERE {_WHERE}", identity
            ).fetchone()
            if row is None or (row["state"] != "complete" and not diagnostic):
                return None
            if page is not None and page > row["page_count"]:
                return None
            records = con.execute(
                f"""SELECT page_number,width_pt,height_pt,rotation,status,native_text,reading_text,payload_json
                    FROM document_page WHERE {_WHERE} AND (? IS NULL OR page_number=?)
                    ORDER BY page_number""",
                (*identity, page, page),
            ).fetchall()
        expected = [page] if page is not None else list(range(1, row["page_count"] + 1))
        if [p["page_number"] for p in records] != expected:
            raise ValueError("stored page set is incomplete")
        result = dict(row)
        for key in ("config", "stats", "errors"):
            result[key] = json.loads(result.pop(f"{key}_json"))
        result["pages"] = []
        for record in records:
            item = dict(record)
            item.update(json.loads(item.pop("payload_json")))
            result["pages"].append(item)
        return result
