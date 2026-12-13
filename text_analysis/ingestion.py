"""Incremental structured extraction against the public original-file port."""

from .document_store import DocumentStore
from .parsers.engine import PARSER_ID, PARSER_VERSION, config, parse


class ReportIngestion:
    """Select registered originals and persist one report at a time."""

    def __init__(self, originals, store: DocumentStore):
        self.originals = originals
        self.store = store

    def failures(self, digest=None):
        return self.store.failures(PARSER_ID, PARSER_VERSION, digest)

    def retry(self, limit):
        if limit < 1:
            raise ValueError("limit must be positive")
        return [self.run_one(row["sha256"]) for row in self.failures()[:limit]]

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
                self.store.record_failure((digest, PARSER_ID, PARSER_VERSION), detail)
                return {"sha256": digest, "state": "partial", "error": detail}
            return {"sha256": digest, "state": "complete"}
        except Exception as exc:  # Each original is an independent batch unit.
            self.store.record_failure((digest, PARSER_ID, PARSER_VERSION), str(exc))
            return {"sha256": digest, "state": "failed", "error": str(exc)}
