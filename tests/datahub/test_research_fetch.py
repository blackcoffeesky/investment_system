from contextlib import closing
from hashlib import sha256
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import pandas as pd

from datahub import intake, registration, sync
from datahub.web import routes
from datahub.check import data_health, freshness
from datahub.core.conn import bind_database, connection
from datahub.core.schema import REPORT_TABLES
from datahub.port import DataPort
from datahub.sources.crawlers import eastmoney
from datahub.sources.crawlers.eastmoney import PdfInput
from tests.datahub.test_pdf_text import _fixture

DAY = "2026-12-02"
NEXT = "2026-12-03"
FIRST = "AP202612021832308713"
SECOND = "AP202612021832307210"


def _item(code, day=DAY):
    return {"infoCode": code, "publishDate": f"{day} 00:00:00", "title": code, "orgSName": "broker"}


def _response(data=None, body=None, **meta):
    response = MagicMock()
    response.__enter__.return_value = response
    response.json.return_value = {"data": data, **meta}
    response.iter_content.return_value = iter((body,))
    return response


def test_research_daily_pagination_failure_replay_and_empty():
    with TemporaryDirectory() as folder:
        db = Path(folder) / "business.sqlite"
        registry = registration.load_registry(targets={"business": db})
        payload = _fixture()
        requests = []
        fail = True
        empty = False

        def request(url, **kwargs):
            if "reportapi" in url:
                params = kwargs["params"]
                requests.append(params)
                if empty:
                    return _response([], TotalPage=0)
                pages = {1: [_item(FIRST), _item("AP202612011832308713", "2026-12-01")],
                         2: [_item(SECOND), _item("AP202612041832308713", "2026-12-04")]}
                if params["qType"] == 0:
                    return _response(pages[params["pageNo"]], TotalPage=2)
                return _response([_item(FIRST)], TotalPage=1)
            return _response(body=b"<html>" if fail and SECOND in url else payload)

        def execute(today, **kwargs):
            with patch.object(eastmoney.requests, "get", side_effect=request) as get:
                detail = sync.run(only=["report_page"], today=today, registry=registry,
                                  **kwargs).iloc[0]
                downloads = [call.args[0] for call in get.call_args_list if "pdf.dfcfw" in call.args[0]]
            return detail, downloads

        detail, downloads = execute(DAY)
        assert detail["status"] == "失败" and detail["item_failures"][0]["item"] == SECOND
        assert detail["item_failures"][0]["stage"] == "source" and len(downloads) == 2
        report = DataPort(db).query_report(sha256(payload).hexdigest())
        assert report is not None and [row["info_code"] for row in report["sources"]] == [FIRST]
        with closing(sqlite3.connect(db)) as con, con:
            assert con.execute("SELECT window_start FROM report_sync").fetchone() == (DAY,)
        fail = False
        detail, _ = execute(NEXT, dry_run=True)
        assert detail["status"] == "dry" and detail["window"] == [DAY, NEXT]
        assert not detail["committed"]
        assert DataPort(db).query_report(sha256(payload).hexdigest()) == report
        requests.clear()
        detail, downloads = execute(NEXT)
        assert detail["committed"] == {"report_original": 1} and len(downloads) == 2
        assert detail["window"] == [DAY, NEXT]
        assert all(r["beginTime"] == DAY and r["endTime"] == NEXT for r in requests)
        assert [r["pageNo"] for r in requests if r["qType"] == 0] == [1, 2]
        detail, downloads = execute(NEXT, start=DAY, end=DAY, param_override={"info_code": FIRST})
        assert detail["rows"] == 0 and len(downloads) == 1
        empty = True
        detail, downloads = execute("2026-12-04")
        assert detail["status"] == "无新增" and not downloads
        with closing(sqlite3.connect(db)) as con, con:
            assert con.execute("SELECT window_start FROM report_sync").fetchone() == ("2026-12-04",)


def test_research_and_financial_sync_share_bound_db_without_metadata_crossing():
    with TemporaryDirectory() as folder:
        db = Path(folder) / "combined.sqlite"
        registry = registration.load_registry(targets={"business": db})
        payload = _fixture()
        calls = []

        def vix(**kwargs):
            with connection(readonly=True) as con:
                calls.append(con.execute("PRAGMA database_list").fetchone()[2])
            return pd.Series([12.0], index=pd.to_datetime([DAY]))

        from dataclasses import replace
        registry = replace(registry, sources={**registry.sources, "vix": replace(registry.sources["vix"], fetch=vix)})
        assert sync.run(only=["vix"], registry=registry, today=DAY, force=True).iloc[0]["rows"] == 1
        assert Path(calls[0]).resolve() == db.resolve()
        port = DataPort(db)
        with closing(sqlite3.connect(db)) as con, con:
            before = con.execute("SELECT * FROM sync_log").fetchall()
        result = intake.submit("research", "business", kind="raw", content=PdfInput(payload),
                               format="pdf", mode="commit", registry=registry)
        assert result.committed["report_page"] == 3
        assert port.query_report(sha256(payload).hexdigest()) is not None
        with closing(sqlite3.connect(db)) as con, con:
            assert con.execute("SELECT * FROM sync_log").fetchall() == before

        assert set(REPORT_TABLES) <= set(port.tables())
        digest = sha256(payload).hexdigest()
        assert len(port.read("report_original", sha256=digest)) == 1
        assert port.read("report_page", sha256=digest, page=2).iloc[0]["status"] == "no_text"
        assert {row["table"] for row in freshness(today=DAY, path=db)} >= set(REPORT_TABLES)
        assert {row["table"] for row in data_health(DAY, path=db)} >= set(REPORT_TABLES)
        sync.run(only=["vix"], registry=registry, today=DAY, force=True)
        with closing(sqlite3.connect(db)) as con, con:
            assert dict(con.execute("SELECT name,n_rows FROM metadata WHERE name LIKE 'report_%'")) == {
                "report_original": 1, "report_page": 3}
            assert con.execute("SELECT COUNT(*) FROM report_page").fetchone() == (3,)
        from fastapi import FastAPI
        from fastapi.responses import JSONResponse
        from fastapi.testclient import TestClient

        app = FastAPI()
        app.include_router(routes.router)

        class Templates:
            def TemplateResponse(self, request, template, context):
                return JSONResponse([row["name"] for row in context["rows"]])

        app.state.templates = Templates()
        with bind_database(db), TestClient(app) as client:
            response = client.get("/data?only=all")
        assert response.status_code == 200
        assert "vix" in response.json() and set(REPORT_TABLES) <= set(response.json())

        assert port.check().empty or "document_state" not in port.check()
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("DELETE FROM report_page WHERE page_number=2")
        from datahub.sources.crawlers.eastmoney import original_directory

        (original_directory(db) / f"{digest}.pdf").write_bytes(b"corrupt")
        assert set(port.check()["document_state"].dropna()) == {"hash_mismatch", "invalid_version"}
