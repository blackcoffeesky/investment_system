from contextlib import redirect_stdout
import hashlib
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import requests

from datahub import intake, registration, research_fetch
from datahub.core.research import query_report
from datahub.sources.api.eastmoney_research import SOURCE_NAME
from tests.datahub.test_pdf_text import _fixture


def _response(*chunks):
    response = MagicMock()
    response.__enter__.return_value = response
    response.iter_content.return_value = iter(chunks)
    return response


def test_eastmoney_manifest_retries_and_reuses_local_research():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "research.sqlite"
        file = db.with_suffix(".pdf")
        content = _fixture()
        file.write_bytes(content)
        digest = hashlib.sha256(content).hexdigest()
        assert intake.main(["research", str(file), "--db", str(db), "--load",
                            "--source", "local", "--info-code", "first"]) == 0
        manifest = db.with_suffix(".json")
        codes = ("AP202612021832308713", "AP202612021832307210", "AP202612021832309678")
        manifest.write_text(json.dumps([{"info_code": code, "title": "test", "org": "broker",
                                         "date": "2026-12-02"} for code in codes]), encoding="utf-8")
        args = ["--db", str(db), "--manifest", str(manifest)]

        def run(responses, load=True):
            output = StringIO()
            with patch("datahub.sources.api.eastmoney_research.requests.get", side_effect=responses) as get:
                with redirect_stdout(output):
                    status = research_fetch.main([*args, "--load"] if load else args)
            assert get.call_count == 3
            assert [call.args[0] for call in get.call_args_list] == [
                f"https://pdf.dfcfw.com/pdf/H3_{code}_1.pdf" for code in codes
            ]
            return status, [json.loads(line) for line in output.getvalue().splitlines()]

        before = query_report(db, digest)
        assert before is not None
        status, preview = run([_response(content) for _ in codes], load=False)
        assert status == 0 and all(row["stage"] == "preview" and row["committed"] == {} for row in preview)
        assert query_report(db, digest) == before
        status, first = run([requests.Timeout("fixture timeout"), _response(b"<html>"),
                             _response(content[:2], content[2:])])
        assert status == 1 and [row["stage"] for row in first] == ["fetch", "fetch", "commit"]
        assert "fixture timeout" in first[0]["error"] and "不是 PDF" in first[1]["error"]
        assert first[2]["committed"] == {"report_source": 1}
        status, retry = run([_response(content) for _ in codes])
        assert status == 0
        assert [row["committed"] for row in retry] == [{"report_source": 1}, {"report_source": 1}, {}]
        found = query_report(db, digest)
        assert found is not None and found["results"] == before["results"]
        network = {row["info_code"]: row for row in found["sources"] if row["source"] == SOURCE_NAME}
        assert set(network) == set(codes)
        assert network[codes[0]]["title"] == "test" and network[codes[0]]["org"] == "broker"
        assert network[codes[0]]["date"] == "2026-12-02"
        assert network[codes[0]]["url"] == f"https://data.eastmoney.com/report/info/{codes[0]}.html"
        registry = registration.research_registry(db)
        assert "eastmoney_research" in registry.sources and "eastmoney_research" not in registry.plans
        assert "eastmoney_research" not in registration.load_registry().sources


def test_eastmoney_invalid_manifest_does_not_fetch_or_open_db():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "research.sqlite"
        manifest = db.with_suffix(".json")
        manifest.write_text('[{"info_code": "https://example.test/injected"}]', encoding="utf-8")
        with patch("datahub.sources.api.eastmoney_research.requests.get") as get:
            assert research_fetch.main(["--db", str(db), "--manifest", str(manifest), "--load"]) == 2
            get.assert_not_called()
        assert not db.exists()
