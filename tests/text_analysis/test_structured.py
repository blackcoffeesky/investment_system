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
from text_analysis.structured import PARSER_ID, PARSER_VERSION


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
