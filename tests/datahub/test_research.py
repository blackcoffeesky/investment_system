from dataclasses import replace
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import sqlite3

from datahub.core import conn
from datahub.port import DataPort
from datahub import intake, pipeline, registration
from datahub.parsers.pdf_text import parse_pdf
from datahub.sources.crawlers.eastmoney import PdfInput, ReportSource, original_directory
from tests.datahub.test_pdf_text import _fixture


SOURCE = ReportSource("fixture", "001", "Title", "Org", "2026-12-06", "https://example.test/report")


def _submit(db, payload, source=SOURCE, mode="commit"):
    registry = registration.load_registry(targets={
        registration.BUSINESS_TARGET: db,
    })
    return intake.submit("research", registration.BUSINESS_TARGET, kind="raw",
                         content=PdfInput(payload, source), mode=mode, format="pdf", registry=registry)


def _failure(db, payload, source=SOURCE):
    try:
        _submit(db, payload, source)
    except pipeline.IntakeError as exc:
        return exc
    raise AssertionError("expected intake failure")


def test_research_identity_origins_versions_and_page_query():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "docs.sqlite"
        original = Path(directory) / "first.pdf"
        renamed = original.with_name("second.pdf")
        original.write_bytes(_fixture())
        preview = _submit(db, original, mode="preview")
        assert not db.exists() and not original_directory(db).exists() and not preview.committed
        first = _submit(db, original)
        digest = hashlib.sha256(original.read_bytes()).hexdigest()
        assert first.committed["report_page"] == 3
        original.rename(renamed)
        assert _submit(db, renamed).committed == {}
        assert _submit(db, renamed, replace(SOURCE, title="", date="")).committed == {}
        other = replace(SOURCE, source="another")
        assert _submit(db, renamed, other).committed == {"report_original": 1}
        upgraded = replace(parse_pdf(renamed), parser_version="next")
        with patch("datahub.sources.crawlers.eastmoney.parse_pdf", return_value=upgraded):
            assert _submit(db, renamed).committed == {"report_page": 3}
        updated = replace(other, title="Revised title")
        assert _submit(db, renamed, updated).committed == {"report_original": 1}
        found = DataPort(db).query_report(digest)
        assert found is not None
        assert {item["title"] for item in found["sources"]} == {"Title", "Revised title"}
        assert len(found["sources"]) == 2 and len(found["results"]) == 2
        selected = DataPort(db).query_report(digest, parser_version=upgraded.parser_version, page=2)
        assert selected["results"] == [{
            "parser_id": upgraded.parser_id, "parser_version": "next", "page_count": 3,
            "pages": [{"page_number": 2, "text": "", "status": "no_text"}],
        }]


def test_research_failures_leave_no_partial_version_or_source():
    from pypdf import PageObject

    class RejectCommit(sqlite3.Connection):
        rejected = False

        def commit(self):
            assert self.execute("SELECT COUNT(*) FROM report_original").fetchone()[0] == 1
            assert self.execute("SELECT COUNT(*) FROM report_page").fetchone()[0] == 0
            assert DataPort(db).query_report(digest) is None
            self.rejected = True
            raise sqlite3.OperationalError("fixture commit refused")

    with TemporaryDirectory() as directory:
        db = Path(directory) / "docs.sqlite"
        payload = _fixture()
        digest = hashlib.sha256(payload).hexdigest()
        root = original_directory(db)
        assert _failure(db, b"<html>").stage == "parse" and not root.exists()
        rejected = sqlite3.connect(db, factory=RejectCommit)
        with patch.object(pipeline, "connect", return_value=rejected):
            result = _failure(db, payload)
        path = root / f"{digest}.pdf"
        assert rejected.rejected and result.stage == "write" and not result.committed
        timestamp = path.stat().st_mtime_ns
        assert path.read_bytes() == payload and DataPort(db).query_report(digest) is None
        with patch.object(PageObject, "extract_text", side_effect=ValueError("page failed")):
            failed = _failure(db, payload)
        assert failed.stage == "parse" and "partial" in str(failed) and "page 1" in str(failed)
        assert failed.committed == {"report_original": 1} and path.stat().st_mtime_ns == timestamp
        port = DataPort(db)
        assert port.query_report(digest)["results"] == []
        assert port.report_original_status(digest)["status"] == "available"
        with conn.transaction(db) as con:
            con.execute("""CREATE TRIGGER reject_page BEFORE INSERT ON report_page
                           WHEN NEW.page_number=2 BEGIN
                           SELECT RAISE(ABORT, 'fixture page write failed'); END""")
        failed = _failure(db, payload)
        assert failed.stage == "write" and "fixture page write failed" in str(failed)
        assert port.query_report(digest)["results"] == []
        with conn.transaction(db) as con:
            con.execute("DROP TRIGGER reject_page")

        connect = conn.connect

        class RejectPageCommit(sqlite3.Connection):
            rejected = False

            def commit(self):
                if self.execute("SELECT COUNT(*) FROM report_page").fetchone()[0]:
                    assert port.query_report(digest)["results"] == []
                    self.rejected = True
                    raise sqlite3.OperationalError("fixture page commit refused")
                super().commit()

        connections = []

        def fail_page_commit(path, **kwargs):
            if kwargs.get("readonly"):
                return connect(path, **kwargs)
            con = sqlite3.connect(path, factory=RejectPageCommit)
            connections.append(con)
            return con

        with patch.object(pipeline, "connect", side_effect=fail_page_commit):
            failed = _failure(db, payload)
        assert connections[-1].rejected and "fixture page commit refused" in str(failed)
        assert port.query_report(digest)["results"] == []
        assert _submit(db, path).committed == {"report_page": 3}
        path.write_bytes(b"changed")
        assert port.report_original_status(digest)["status"] == "hash_mismatch"
        path.unlink()
        assert port.report_original_status(digest)["status"] == "missing"


def test_research_file_cli_without_source():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "docs.sqlite"
        pdf = db.with_suffix(".pdf")
        pdf.write_bytes(_fixture())
        args = ["research", str(pdf), "--db", str(db)]
        assert intake.main(args) == 0 and not db.exists()
        assert intake.main([*args, "--load"]) == 0
        found = DataPort(db).query_report(hashlib.sha256(pdf.read_bytes()).hexdigest())
        assert found is not None and found["sources"] == []
