"""Incremental structured extraction against the public original-file port."""

from contextlib import closing
from datetime import datetime, timezone
import sqlite3

from .document_store import DocumentStore
from .structured import PARSER_ID, PARSER_VERSION, config, parse


class ReportIngestion:
    """Select registered originals and persist one report at a time."""

    def __init__(self, originals, store: DocumentStore):
        self.originals = originals
        self.store = store

    def failures(self, digest: str | None = None) -> list[dict]:
        if not self.store.db.is_file():
            return []
        with closing(
            sqlite3.connect(self.store.db.as_uri() + "?mode=ro", uri=True)
        ) as con:
            con.row_factory = sqlite3.Row
            if not con.execute(
                "SELECT 1 FROM sqlite_master WHERE name='document_failure'"
            ).fetchone():
                return []
            return [
                dict(row)
                for row in con.execute(
                    """SELECT * FROM document_failure WHERE parser_id=? AND parser_version=?
                AND (? IS NULL OR sha256=?) ORDER BY last_at_utc,sha256""",
                    (PARSER_ID, PARSER_VERSION, digest, digest),
                )
            ]

    def pending(self, limit: int) -> list[str]:
        if limit < 1:
            raise ValueError("limit must be positive")
        complete = self.store.completed(PARSER_ID, PARSER_VERSION, config())
        failures = {row["sha256"]: row["last_at_utc"] for row in self.failures()}
        candidates = {
            r["sha256"]
            for r in self.originals.list_report_originals()
            if r["relative_path"] is not None
        } - complete
        return sorted(candidates, key=lambda key: (failures.get(key, ""), key))[:limit]

    def _failure(self, digest, error):
        self.store.db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.store.db, timeout=30)) as con, con:
            con.execute("""CREATE TABLE IF NOT EXISTS document_failure(
                sha256 TEXT NOT NULL, parser_id TEXT NOT NULL, parser_version TEXT NOT NULL,
                last_at_utc TEXT NOT NULL, error TEXT NOT NULL, attempts INTEGER NOT NULL,
                PRIMARY KEY(parser_id,parser_version,sha256))""")
            con.execute(
                """INSERT INTO document_failure VALUES (?,?,?,?,?,1)
                ON CONFLICT(parser_id,parser_version,sha256) DO UPDATE SET
                last_at_utc=excluded.last_at_utc,error=excluded.error,attempts=attempts+1""",
                (
                    digest,
                    PARSER_ID,
                    PARSER_VERSION,
                    datetime.now(timezone.utc).isoformat(),
                    error,
                ),
            )

    def run_one(self, digest: str) -> dict:
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError("invalid original hash")
        frozen = config()
        if self.store.is_complete(digest, PARSER_ID, PARSER_VERSION, frozen):
            return {"sha256": digest, "state": "reused"}
        try:
            doc, content = parse(self.originals.read_report_file(digest), digest)
            self.store.save(doc, frozen, images=content)
            errors = [str(err) for p in doc["pages"] for err in p["errors"]]
            if any(p["status"] in {"partial", "failed"} for p in doc["pages"]):
                detail = "; ".join(errors) or "incomplete page"
                self._failure(digest, detail)
                return {"sha256": digest, "state": "partial", "error": detail}
            return {"sha256": digest, "state": "complete"}
        except Exception as exc:  # Each original is an independent batch unit.
            self._failure(digest, str(exc))
            return {"sha256": digest, "state": "failed", "error": str(exc)}
