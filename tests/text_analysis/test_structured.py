"""Exercise the structured CLI, exact versions, and batch failure scheduling."""

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from text_analysis import __main__ as cli
from text_analysis.document_store import DocumentStore
from text_analysis.ingestion import ReportIngestion
from text_analysis.parsers.engine import PARSER_ID, PARSER_VERSION


class Originals:
    def __init__(self, path):
        self.db_path = path
        self.reads = []

    def list_report_originals(self):
        return [{"sha256": c * 64, "relative_path": c} for c in "abc"]

    def read_report_file(self, digest):
        self.reads.append(digest)
        if digest.startswith("a"):
            raise FileNotFoundError("fixture missing")
        return digest.encode()


def parsed(data, digest):
    assert data == digest.encode()
    return dict(
        sha256=digest,
        parser_id=PARSER_ID,
        parser_version=PARSER_VERSION,
        pages=[
            dict(
                page_number=1,
                width=30,
                height=50,
                rotation=0,
                status="text",
                native_text="native",
                errors=[],
                blocks=[dict(type="heading", text="正文", order=1)],
            )
        ],
    ), {}


def test_pending_failure_rotation_and_cli_query():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        db = root / "text.sqlite"
        originals = Originals(root / "original.sqlite")
        runner = ReportIngestion(originals, DocumentStore(db))

        def call(args):
            out = io.StringIO()
            with (
                patch.object(cli, "DataPort", return_value=originals),
                patch(
                    "sys.argv", ["text_analysis", "--db", str(db), "structured", *args]
                ),
                redirect_stdout(out),
            ):
                result = cli.main()
            return result, json.loads(out.getvalue())

        with patch("text_analysis.ingestion.parse", parsed):
            assert runner.pending(2) == ["a" * 64, "b" * 64] and not originals.reads
            code, rows = call(["batch", "--limit", "2"])
            assert code == 1 and [r["state"] for r in rows] == ["failed", "complete"]
            assert runner.pending(1) == ["c" * 64]
            assert runner.failures("a" * 64)[0]["attempts"] == 1
            assert call(["parse", "b" * 64])[1]["state"] == "reused"
            assert len(originals.reads) == 2
            _, block = call(
                [
                    "query",
                    "b" * 64,
                    "--version",
                    PARSER_VERSION,
                    "--page",
                    "1",
                    "--block",
                    "1",
                ]
            )
            assert block["block"]["text"] == "正文"
            assert call(["query", "b" * 64, "--version", "unknown"]) == (1, None)


def test_unresolved_failure_lifecycle():
    import sqlite3
    from contextlib import closing
    from concurrent.futures import ThreadPoolExecutor

    with TemporaryDirectory() as tmp:
        db = Path(tmp) / "state.sqlite"
        store = DocumentStore(db)
        digest = "b" * 64
        key = (digest, PARSER_ID, PARSER_VERSION)
        older = (digest, PARSER_ID, "older")
        store.record_failure(older, "old")
        store.record_failure(key, "first")
        before = store.failures(*key[1:])[0]["last_at_utc"]
        store.record_failure(key, "second")
        row = store.failures(*key[1:])[0]
        assert row["attempts"] == 2 and row["last_at_utc"] >= before
        doc, _ = parsed(digest.encode(), digest)
        with closing(sqlite3.connect(db)) as peer, peer:
            peer.execute(
                "CREATE TRIGGER abort_resolution BEFORE DELETE ON document_failure "
                "WHEN OLD.error='second' BEGIN SELECT RAISE(ABORT,'injected'); END"
            )
        try:
            store.save(doc, {"fixture": True})
        except sqlite3.Error as exc:
            assert str(exc) == "injected"
        else:
            raise AssertionError("fault not reached")
        assert store.failures(*key[1:])[0]["attempts"] == 2
        assert not store.versions(digest)
        with closing(sqlite3.connect(db)) as peer, peer:
            peer.execute("DROP TRIGGER abort_resolution")
        with ThreadPoolExecutor(2) as pool:
            a = pool.submit(store.save, doc, {"fixture": True})
            b = pool.submit(store.record_failure, key, "late")
            assert a.result()
            b.result()
        assert not store.failures(*key[1:])
        assert store.failures(*older[1:])
        with closing(sqlite3.connect(db)) as peer, peer:
            peer.execute(
                "INSERT INTO document_failure VALUES (?,?,?,?,?,?)",
                (*key, before, "stale", 1),
            )
        assert not store.failures(*key[1:])
        assert not store.save(doc, {"fixture": True})
        with closing(sqlite3.connect(db)) as peer:
            assert peer.execute(
                "SELECT parser_version FROM document_failure"
            ).fetchall() == [("older",)]


def test_explicit_retry_can_process_failed_before_new():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        originals = Originals(root / "source.sqlite")
        runner = ReportIngestion(originals, DocumentStore(root / "pages.sqlite"))
        with patch("text_analysis.ingestion.parse", parsed):
            assert runner.run_one("a" * 64)["state"] == "failed"
            assert runner.pending(1) == ["b" * 64]
            with patch.object(originals, "read_report_file", return_value=b"a" * 64):
                assert runner.retry(1) == [{"sha256": "a" * 64, "state": "complete"}]
            assert runner.failures() == []
