"""Immutable, versioned SQLite snapshots of structured PDF pages."""

from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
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
_CONTENT_DDL = """
CREATE TABLE IF NOT EXISTS image_content (
    image_sha256 TEXT PRIMARY KEY NOT NULL, mime_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK(size_bytes > 0), content BLOB NOT NULL,
    CHECK(size_bytes = length(content))
)
"""
_IMAGE_DDL = """
CREATE TABLE IF NOT EXISTS document_image (
    evidence_id TEXT PRIMARY KEY NOT NULL,
    sha256 TEXT NOT NULL, parser_id TEXT NOT NULL, parser_version TEXT NOT NULL,
    page_number INTEGER NOT NULL, block_order INTEGER NOT NULL,
    purpose TEXT NOT NULL, figure_type TEXT, status TEXT NOT NULL,
    crop_bbox_json TEXT NOT NULL, pixel_width INTEGER NOT NULL, pixel_height INTEGER NOT NULL,
    extraction_version TEXT NOT NULL, image_sha256 TEXT NOT NULL REFERENCES image_content,
    UNIQUE(sha256,parser_id,parser_version,page_number,block_order),
    FOREIGN KEY(sha256,parser_id,parser_version,page_number)
       REFERENCES document_page ON DELETE CASCADE
)
"""
_FAILURE_DDL = """CREATE TABLE IF NOT EXISTS document_failure(
    sha256 TEXT NOT NULL, parser_id TEXT NOT NULL, parser_version TEXT NOT NULL,
    last_at_utc TEXT NOT NULL, error TEXT NOT NULL, attempts INTEGER NOT NULL,
    PRIMARY KEY(parser_id,parser_version,sha256))"""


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


def _evidence(document, identity, content):
    from .images import _key as image_key

    rows = []
    declared = {record["evidence_id"]: record for record in document.get("images", [])}
    if len(declared) != len(document.get("images", [])):
        raise ValueError("duplicate evidence IDs")
    for page in document["pages"]:
        number = page["page_number"]
        for block in page["blocks"]:
            target = block.get("review_image", block)
            ref = target.get("evidence_id")
            if not ref:
                if ("review_image" in block or block["type"] == "figure") and (
                    page["status"] not in {"partial", "failed"}
                    or target.get("status") != "failed"
                ):
                    raise ValueError("visual block has no image evidence")
                continue
            record = declared.pop(ref, None)
            if record is None:
                raise ValueError("unregistered or repeated image reference")
            box = record["crop_bbox"]
            version = record["extraction_version"]
            if (
                tuple(record[k] for k in ("sha256", "parser_id", "parser_version"))
                != identity
                or record["page_number"] != number
                or record["order"] != block["order"]
                or any(
                    target[k] != record[k]
                    for k in ("crop_bbox", "image_sha256", "extraction_version")
                )
                or image_key(identity, number, box, version) != ref
            ):
                raise ValueError(
                    "image evidence does not match document, page or block"
                )
            w, h = record["pixel_size"]
            purpose = record["purpose"]
            if purpose != target.get("purpose", "figure") or purpose not in {
                "figure",
                "table_review",
            }:
                raise ValueError("invalid evidence purpose")
            if (
                min(w, h) <= 0
                or len(box) != 4
                or not (
                    0 <= box[0] < box[2] <= page["width"] + 0.05
                    and 0 <= box[1] < box[3] <= page["height"] + 0.05
                )
            ):
                raise ValueError("invalid crop geometry")
            rows.append(
                (
                    ref,
                    *identity,
                    number,
                    block["order"],
                    purpose,
                    block.get("figure_type"),
                    target["status"],
                    _json(box),
                    w,
                    h,
                    version,
                    record["image_sha256"],
                )
            )
    if declared or {r[-1] for r in rows} != set(content):
        raise ValueError("evidence and image content do not match")
    for digest, data in content.items():
        if (
            not isinstance(data, bytes)
            or not data.startswith(b"\x89PNG\r\n\x1a\n")
            or sha256(data).hexdigest() != digest
        ):
            raise ValueError("invalid PNG or image checksum")
    return rows


def _prepare(document, config):
    identity = _key(
        document["sha256"], document["parser_id"], document["parser_version"]
    )
    if not config or "dev" in identity[2].lower():
        raise ValueError("persistence requires a frozen version and its configuration")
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
        payload["blocks"] = []
        for block in blocks:
            clean = {k: v for k, v in block.items() if k != "image_path"}
            if "review_image" in clean:
                clean["review_image"] = {
                    k: v for k, v in clean["review_image"].items() if k != "image_path"
                }
            payload["blocks"].append(clean)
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


def database_path(db, original_db):
    path = (
        db
        or Path(
            os.environ.get("TEXT_ANALYSIS_DB")
            or Path(__file__).with_name("text_analysis.sqlite")
        )
    ).resolve()
    original = Path(original_db).resolve()
    if path == original or (
        path.exists() and original.exists() and path.samefile(original)
    ):
        raise ValueError("页库和原件库必须独立")
    return path


class DocumentStore:
    """Explicitly bound text-analysis database. Queries require the exact version."""

    def __init__(self, db: Path):
        self.db = Path(db).resolve()

    def _connect(self):
        return sqlite3.connect(self.db, timeout=30, isolation_level=None)

    def save(
        self, document: dict, config: dict, *, images: dict[str, bytes] | None = None
    ) -> bool:
        """Store pages atomically. Return False on an identical retry."""
        identity, rows, errors, incomplete = _prepare(document, config)
        config_json = _json(config)
        cfg_hash = sha256(config_json.encode("utf8")).hexdigest()
        content = images or {}
        evidence = _evidence(document, identity, content)
        payload_hash = _hash(
            [_FORMAT_VERSION, rows, evidence] if evidence else [_FORMAT_VERSION, rows]
        )
        self.db.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as con:
            con.execute("PRAGMA foreign_keys=ON")
            con.execute("BEGIN IMMEDIATE")
            try:
                con.execute(_DOCUMENT_DDL)
                con.execute(_FAILURE_DDL)
                con.execute(_PAGE_DDL)
                con.execute(_CONTENT_DDL)
                con.execute(_IMAGE_DDL)
                con.execute(
                    "CREATE INDEX IF NOT EXISTS parse_schedule ON document_parse(parser_id,parser_version,config_sha256)"
                )
                conflict = con.execute(
                    """SELECT 1 FROM document_parse WHERE parser_id=? AND parser_version=?
                       AND config_sha256<? UNION ALL SELECT 1 FROM document_parse
                       WHERE parser_id=? AND parser_version=? AND config_sha256>? LIMIT 1""",
                    (*identity[1:], cfg_hash, *identity[1:], cfg_hash),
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
                        for digest, data in content.items():
                            saved = con.execute(
                                "SELECT content FROM image_content WHERE image_sha256=?",
                                (digest,),
                            ).fetchone()
                            if saved is None or saved[0] != data:
                                raise ValueError("stored image checksum conflict")
                        if state == "complete":
                            self._clear_failure(con, identity)
                        con.commit()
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
                for digest, data in content.items():
                    stored = con.execute(
                        "SELECT content FROM image_content WHERE image_sha256=?",
                        (digest,),
                    ).fetchone()
                    if stored is None:
                        con.execute(
                            "INSERT INTO image_content VALUES (?,?,?,?)",
                            (digest, "image/png", len(data), data),
                        )
                    elif stored[0] != data:
                        raise ValueError("stored image checksum conflict")
                con.executemany(
                    "INSERT INTO document_image VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    evidence,
                )
                if state == "complete":
                    self._clear_failure(con, identity)
                con.commit()
            except BaseException:
                con.rollback()
                raise
        return True

    def head(
        self, digest: str, *, parser_id: str, parser_version: str
    ) -> dict | None:
        """Read exact snapshot identity and status without decoding any page or image."""
        identity = _key(digest, parser_id, parser_version)
        con = self._read("document_parse")
        if con is None:
            return None
        with closing(con):
            row = con.execute(
                f"""SELECT sha256,parser_id,parser_version,payload_sha256,
                    state,page_count,format_version FROM document_parse WHERE {_WHERE}""",
                identity,
            ).fetchone()
        return dict(row) if row is not None else None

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
            page_filter = "" if page is None else " AND page_number=?"
            records = con.execute(
                f"""SELECT page_number,width_pt,height_pt,rotation,status,native_text,reading_text,payload_json
                    FROM document_page WHERE {_WHERE} {page_filter}
                    ORDER BY page_number""",
                identity if page is None else (*identity, page),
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

    def block(
        self,
        digest: str,
        *,
        parser_id: str,
        parser_version: str,
        page: int,
        order: int,
        diagnostic: bool = False,
    ) -> dict | None:
        if order < 1:
            raise ValueError("block order starts at 1")
        result = self.query(
            digest,
            parser_id=parser_id,
            parser_version=parser_version,
            page=page,
            diagnostic=diagnostic,
        )
        if result is None:
            return None
        block = next(
            (b for b in result["pages"][0].get("blocks", ()) if b["order"] == order),
            None,
        )
        if block is None:
            return None
        return {
            "sha256": result["sha256"],
            "parser_id": result["parser_id"],
            "parser_version": result["parser_version"],
            "page_number": page,
            "block": block,
        }

    def _read(self, table):
        """Return a bound read-only connection, or None before initialization."""
        if not self.db.is_file():
            return None
        con = sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)
        if not con.execute(
            "SELECT 1 FROM sqlite_master WHERE name=?", (table,)
        ).fetchone():
            con.close()
            return None
        con.row_factory = sqlite3.Row
        return con

    def versions(self, digest: str) -> list[dict]:
        con = self._read("document_parse")
        if con is None:
            return []
        with closing(con):
            return [
                dict(row)
                for row in con.execute(
                    """SELECT sha256,parser_id,parser_version,state,page_count,created_at_utc
                FROM document_parse WHERE sha256=? ORDER BY parser_id,parser_version""",
                    (digest,),
                )
            ]

    def completed(self, parser_id: str, parser_version: str, config: dict) -> set[str]:
        con = self._read("document_parse")
        if con is None:
            return set()
        with closing(con):
            return {
                row[0]
                for row in con.execute(
                    """SELECT sha256 FROM document_parse
                WHERE parser_id=? AND parser_version=? AND config_sha256=? AND state='complete'""",
                    (parser_id, parser_version, _hash(config)),
                )
            }

    def image(
        self,
        evidence_id: str,
        *,
        content: bool = False,
        diagnostic_identity: tuple[str, str, str] | None = None,
    ) -> dict | None:
        con = self._read("document_image")
        if con is None:
            return None
        with closing(con):
            con.execute("BEGIN")
            row = con.execute(
                """SELECT i.* FROM document_image i JOIN document_parse p
                   USING(sha256,parser_id,parser_version)
                   WHERE evidence_id=? AND (p.state='complete' OR (i.sha256=? AND i.parser_id=? AND i.parser_version=?))""",
                (evidence_id, *(diagnostic_identity or (None, None, None))),
            ).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["crop_bbox"] = json.loads(result.pop("crop_bbox_json"))
            if content:
                mime, size, data = con.execute(
                    "SELECT mime_type,size_bytes,content FROM image_content WHERE image_sha256=?",
                    (row["image_sha256"],),
                ).fetchone()
                if len(data) != size or sha256(data).hexdigest() != row["image_sha256"]:
                    raise ValueError("stored image checksum mismatch")
                result.update(mime_type=mime, size_bytes=size, content=data)
            return result

    def is_complete(
        self, digest: str, parser_id: str, parser_version: str, config: dict
    ) -> bool:
        con = self._read("document_parse")
        if con is None:
            return False
        with closing(con):
            return (
                con.execute(
                    f"SELECT 1 FROM document_parse WHERE {_WHERE} AND config_sha256=? AND state='complete'",
                    (*_key(digest, parser_id, parser_version), _hash(config)),
                ).fetchone()
                is not None
            )

    @staticmethod
    def _clear_failure(con, identity):
        con.execute(f"DELETE FROM document_failure WHERE {_WHERE}", identity)

    def record_failure(self, identity, error):
        self.db.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            con.execute(_DOCUMENT_DDL)
            con.execute(_FAILURE_DDL)
            if con.execute(
                f"SELECT 1 FROM document_parse WHERE {_WHERE} AND state='complete'",
                identity,
            ).fetchone():
                self._clear_failure(con, identity)
                return
            con.execute(
                """INSERT INTO document_failure VALUES (?,?,?,?,?,1)
                ON CONFLICT(parser_id,parser_version,sha256) DO UPDATE SET
                last_at_utc=excluded.last_at_utc,error=excluded.error,attempts=attempts+1""",
                (*identity, datetime.now(timezone.utc).isoformat(), error),
            )

    def failures(self, parser_id, parser_version, digest=None):
        con = self._read("document_failure")
        if con is None:
            return []
        with closing(con):
            con.execute("BEGIN")
            has_parse = con.execute(
                "SELECT 1 FROM sqlite_master WHERE name='document_parse'"
            ).fetchone()
            guard = (
                """AND NOT EXISTS (SELECT 1 FROM document_parse p WHERE p.sha256=f.sha256
                AND p.parser_id=f.parser_id AND p.parser_version=f.parser_version AND p.state='complete')"""
                if has_parse
                else ""
            )
            return [
                dict(row)
                for row in con.execute(
                    f"""SELECT f.* FROM document_failure f
                WHERE f.parser_id=? AND f.parser_version=? AND (? IS NULL OR f.sha256=?)
                {guard} ORDER BY last_at_utc,sha256""",
                    (parser_id, parser_version, digest, digest),
                )
            ]
