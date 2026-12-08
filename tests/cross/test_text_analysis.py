from contextlib import closing
from hashlib import sha256
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from datahub import intake, registration
from datahub.port import DataPort
from text_analysis.pages import DDL, ReportPages
from tests.datahub.test_pdf_text import _fixture


def test_intake_and_analysis_use_separate_databases():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "originals.sqlite"
        registry = registration.load_registry(targets={"business": db})
        port = DataPort(db)
        pages = ReportPages(port, Path(directory) / "pages.sqlite")
        data = _fixture()
        digest = sha256(data).hexdigest()
        args = ("research", "business")
        options = dict(kind="raw", content=data, format="pdf", registry=registry)
        assert intake.submit(*args, **options).written_rows == 0
        assert not db.exists() and not pages.db.exists()
        assert intake.submit(*args, **options, mode="commit").written_rows == 1
        assert port.list_report_originals(digest)[0]["origins"][0]["source"] == "manual"
        assert port.read_report_file(digest) == data and pages.pending(1) == [digest]
        with closing(sqlite3.connect(pages.db)) as con, con:
            con.execute(DDL)
            con.execute("""CREATE TRIGGER reject_page BEFORE INSERT ON report_page
                           WHEN new.page_number=2 BEGIN SELECT RAISE(ABORT,'fixture page failure'); END""")
        try:
            pages.parse(digest)
        except sqlite3.IntegrityError as exc:
            assert "fixture page failure" in str(exc)
        else:
            raise AssertionError("expected transaction failure")
        assert pages.query(digest) == []
        with closing(sqlite3.connect(pages.db)) as con, con:
            assert con.execute("SELECT COUNT(*) FROM report_page").fetchone()[0] == 0
            con.execute("DROP TRIGGER reject_page")
        assert pages.parse(digest) == 3 and pages.parse(digest) == 0
        assert pages.pending(1) == []
        assert pages.query(digest, page=2)[0]["pages"] == [
            {"page_number": 2, "status": "no_text", "text": ""}]
        with closing(sqlite3.connect(db)) as con, con:
            con.execute(DDL)
            con.execute("ATTACH DATABASE ? AS parsed", (str(pages.db),))
            con.execute("INSERT INTO main.report_page SELECT * FROM parsed.report_page")
        copied = ReportPages(port, Path(directory) / "copied.sqlite")
        assert copied.migrate_legacy(drop=True) == 3
        assert copied.query(digest) == pages.query(digest)
        with closing(sqlite3.connect(db)) as con:
            assert not con.execute("SELECT 1 FROM sqlite_master WHERE name='report_page'").fetchone()


def test_parse_failure_preserves_original():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "originals.sqlite"
        registry = registration.load_registry(targets={"business": db})
        data = b"%PDF-broken"
        intake.submit("research", "business", kind="raw", content=data, format="pdf",
                      registry=registry, mode="commit")
        port = DataPort(db)
        pages = ReportPages(port, Path(directory) / "pages.sqlite")
        digest = sha256(data).hexdigest()
        try:
            pages.parse(digest)
        except ValueError as exc:
            assert "open_failed" in str(exc)
        else:
            raise AssertionError("expected invalid PDF")
        assert port.read_report_file(digest) == data and not pages.db.exists()
