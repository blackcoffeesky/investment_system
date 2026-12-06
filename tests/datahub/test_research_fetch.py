from contextlib import redirect_stdout
import hashlib
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import requests

from datahub import intake, registration, sync
from datahub.port import DataPort
from datahub.sources.crawlers.eastmoney import SOURCE_NAME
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
        codes = ("AP202612021832308713", "AP202612021832307210", "AP202612021832309678")
        args = ["--source", "eastmoney_research", "--target", "research", "--db", str(db),
                "--param", "title=test", "--param", "org=broker", "--param", "date=2026-12-02"]
        port = DataPort(db)

        def run(responses, load=True):
            output = StringIO()
            with patch("datahub.sources.crawlers.eastmoney.requests.get", side_effect=responses) as get:
                with redirect_stdout(output):
                    statuses = [
                        sync.main([*args, "--param", f"info_code={code}"] + ([] if load else ["--dry-run"]))
                        for code in codes
                    ]
            assert get.call_count == 3
            assert [call.args[0] for call in get.call_args_list] == [
                f"https://pdf.dfcfw.com/pdf/H3_{code}_1.pdf" for code in codes
            ]
            return max(statuses), [json.loads(line) for line in output.getvalue().splitlines()]

        before = port.query_report(digest)
        assert before is not None
        status, preview = run([_response(content) for _ in codes], load=False)
        assert status == 0 and all(row["stage"] == "preview" and row["committed"] == {} for row in preview)
        assert port.query_report(digest) == before
        status, first = run([requests.Timeout("fixture timeout"), _response(b"<html>"),
                             _response(content[:2], content[2:])])
        assert status == 1 and [row["stage"] for row in first] == ["fetch", "fetch", "commit"]
        assert "fixture timeout" in first[0]["error"] and "不是 PDF" in first[1]["error"]
        assert first[2]["committed"] == {"report_source": 1}
        status, retry = run([_response(content) for _ in codes])
        assert status == 0
        assert [row["committed"] for row in retry] == [{"report_source": 1}, {"report_source": 1}, {}]
        found = port.query_report(digest)
        assert found is not None and found["results"] == before["results"]
        network = {row["info_code"]: row for row in found["sources"] if row["source"] == SOURCE_NAME}
        assert set(network) == set(codes)
        assert network[codes[0]]["title"] == "test" and network[codes[0]]["org"] == "broker"
        assert network[codes[0]]["date"] == "2026-12-02"
        assert network[codes[0]]["url"] == f"https://data.eastmoney.com/report/info/{codes[0]}.html"
        registry = registration.research_registry(db)
        assert "eastmoney_research" in registry.sources and "eastmoney_research" not in registry.plans
        default = registration.load_registry()
        assert "eastmoney_research" in default.sources and "research" not in default.intake_datasets()
        assert tuple(registry.plans) == tuple(default.plans) == registration._PLAN_ORDER
        assert len(registry.plans) == 31


def test_eastmoney_invalid_request_does_not_fetch_or_open_db():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "research.sqlite"
        selection = ["--source", "eastmoney_research", "--target", "research"]
        with patch("datahub.sources.crawlers.eastmoney.requests.get") as get:
            assert sync.main(selection) == 2
            assert sync.main([*selection, "--db", str(db), "--param", "title=test",
                              "--param", "org=broker", "--param", "date=2026-12-02",
                              "--param", "info_code=https://example.test/injected"]) == 1
            get.assert_not_called()
        assert not db.exists()
