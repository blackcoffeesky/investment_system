from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import sqlite3

from datahub.core import conn
from datahub.core.research import ReportSource, query_report
from datahub.research import import_report
from tests.datahub.test_pdf_text import _fixture


SOURCE = ReportSource("fixture", "001", "Title", "Org", "2026-12-06", "https://example.test/report")


def test_research_identity_origins_versions_and_page_query():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "docs.sqlite"
        original = Path(directory) / "first.pdf"
        renamed = original.with_name("second.pdf")
        original.write_bytes(_fixture())
        first = import_report(db, original, SOURCE)
        digest = first.document.sha256
        assert first.status == "stored"
        original.rename(renamed)
        assert import_report(db, renamed, SOURCE).status == "already_stored"
        other = replace(SOURCE, source="another")
        assert import_report(db, renamed, other).status == "already_stored"
        upgraded = replace(first.document, parser_version="next")
        with patch("datahub.research.parse_pdf", return_value=upgraded):
            assert import_report(db, renamed, SOURCE).status == "stored"
        found = query_report(db, digest)
        assert len(found["sources"]) == 2 and len(found["results"]) == 2
        selected = query_report(db, digest, parser_version=upgraded.parser_version, page=2)
        assert selected["results"] == [{
            "parser_id": upgraded.parser_id, "parser_version": "next", "page_count": 3,
            "pages": [{"page_number": 2, "text": "", "status": "no_text"}],
        }]


def test_research_failures_leave_no_partial_version_or_source():
    from pypdf import PageObject

    class RejectCommit(sqlite3.Connection):
        rejected = False

        def commit(self):
            assert self.execute("SELECT COUNT(*) FROM report_page").fetchone()[0] == 3
            assert query_report(db, digest) is None
            self.rejected = True
            raise sqlite3.OperationalError("fixture commit refused")

    with TemporaryDirectory() as directory:
        db = Path(directory) / "docs.sqlite"
        payload = _fixture()
        assert import_report(db, b"%PDF-broken", SOURCE).status == "open_failed"
        with patch.object(PageObject, "extract_text", side_effect=ValueError("page failed")):
            failed = import_report(db, payload, SOURCE)
        assert failed.status == "partial"
        digest = failed.document.sha256
        assert query_report(db, digest) is None
        rejected = sqlite3.connect(db, factory=RejectCommit)
        connect = conn.connect

        def fail_writer(path, timeout=30.0, *, readonly=False):
            return connect(path, timeout, readonly=True) if readonly else rejected

        with patch.object(conn, "connect", side_effect=fail_writer):
            result = import_report(db, payload, SOURCE)
        assert rejected.rejected and result.status == "storage_failed"
        assert "fixture commit refused" in result.error and query_report(db, digest) is None
        assert import_report(db, payload, SOURCE).status == "stored"
        before = query_report(db, digest)
        with conn.transaction(db) as con:
            con.execute("""CREATE TRIGGER reject_page BEFORE INSERT ON report_page
                           WHEN NEW.page_number=2 BEGIN
                           SELECT RAISE(ABORT, 'fixture page write failed'); END""")
        upgraded = replace(result.document, parser_version="next")
        with patch("datahub.research.parse_pdf", return_value=upgraded):
            failed = import_report(db, payload, replace(SOURCE, source="other"))
            assert failed.status == "storage_failed" and "fixture page write failed" in failed.error
            assert query_report(db, digest) == before
            with conn.transaction(db) as con:
                con.execute("DROP TRIGGER reject_page")
            assert import_report(db, payload, replace(SOURCE, source="other")).status == "stored"
