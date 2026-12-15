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
from datahub.sources.reports import eastmoney, originals
from datahub.sources.reports.originals import PdfInput
from tests.datahub.test_pdf_text import _fixture

DAY = "2026-12-02"
NEXT = "2026-12-03"
FIRST = "AP202612021832308713"
SECOND = "AP202612021832307210"


def _item(code, day=DAY):
    return {"infoCode": code, "publishDate": f"{day} 00:00:00", "title": code, "orgSName": "broker",
            "reportType": 3, "industryCode": "1036", "industryName": "半导体"}


def _response(data=None, body=None, **meta):
    response = MagicMock()
    response.__enter__.return_value = response
    pagination = {"hits": len(data), "size": len(data), "pageNo": 1, "TotalPage": int(bool(data))} if isinstance(data, list) else {}
    response.json.return_value = {"data": data, **pagination, **meta}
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
                pages = {1: [_item(FIRST)] + [_item(f"AP202612010000{i:04d}", "2026-12-01") for i in range(49)],
                         2: [_item(SECOND), _item("AP202612041832308713", "2026-12-04")]}
                if params["qType"] == 1:
                    page = params["pageNo"]
                    return _response(pages[page], hits=52, pageNo=page, TotalPage=2)
                return _response([], TotalPage=0)
            return _response(body=b"<html>" if fail and SECOND in url else payload)

        def execute(today, **kwargs):
            with (patch.object(eastmoney.requests, "get", side_effect=request) as get,
                  patch.object(sync, "MISSING_DIR", Path(folder) / "logs")):
                detail = sync.run(only=["report_original"], today=today, registry=registry,
                                  **kwargs).iloc[0]
                downloads = [call.args[0] for call in get.call_args_list if "pdf.dfcfw" in call.args[0]]
            return detail, downloads

        detail, downloads = execute(DAY, param_override={"max_pages": "1"})
        assert detail["stage"] == "source" and "分页上限" in detail["msg"] and not downloads

        detail, downloads = execute(DAY)
        assert detail["status"] == "失败" and SECOND in detail["msg"]
        assert detail["stage"] == "source" and len(downloads) == 2
        digest = sha256(payload).hexdigest()
        port = DataPort(db)
        assert not port.list_report_originals(digest)
        assert not originals.original_directory(db).exists()
        with closing(sqlite3.connect(db)) as con, con:
            assert con.execute("SELECT name,last_at FROM sync_log").fetchall() == []
            con.execute("""CREATE TRIGGER reject_scan BEFORE INSERT ON sync_log
                           BEGIN SELECT RAISE(ABORT, 'fixture cursor refused'); END""")
        fail = False
        before_preview = db.read_bytes()
        detail, downloads = execute(NEXT, start=DAY, end=NEXT, dry_run=True)
        assert detail["status"] == "dry" and not downloads
        assert [r["info_code"] for r in detail["listing_preview"]] == [FIRST, SECOND]
        assert db.read_bytes() == before_preview
        assert not port.list_report_originals(digest) and not originals.original_directory(db).exists()

        with patch.object(originals, "publish_pdf", side_effect=OSError("fixture publication refused")):
            detail, _ = execute(NEXT, start=DAY, end=NEXT)
        assert detail["stage"] == "source" and "fixture publication refused" in detail["msg"]
        assert not port.list_report_originals(digest)

        class RejectOriginalCommit(sqlite3.Connection):
            rejected = False

            def commit(self):
                if self.execute("SELECT 1 FROM sqlite_master WHERE name='report_original'").fetchone():
                    if self.execute("SELECT 1 FROM report_original").fetchone() and not self.rejected:
                        self.rejected = True
                        raise sqlite3.OperationalError("fixture original commit refused")
                super().commit()

        failing = sqlite3.connect(db, factory=RejectOriginalCommit)
        with patch.object(sync, "connect", return_value=failing):
            detail, _ = execute(NEXT, start=DAY, end=NEXT)
        assert failing.rejected and detail["stage"] == "data"
        assert "fixture original commit refused" in detail["msg"] and detail["committed"] == {}
        assert not port.list_report_originals(digest)
        published = originals.original_directory(db) / f"{digest}.pdf"
        before_retry = published.stat().st_mtime_ns

        detail, _ = execute(NEXT, start=DAY, end=NEXT)
        assert detail["stage"] == "sync" and "fixture cursor refused" in detail["msg"]
        assert detail["committed"] == {"report_original": 1}
        assert published.stat().st_mtime_ns == before_retry
        report = port.list_report_originals(digest)
        assert len(report[0]["origins"]) == 2
        mixed = intake.submit("research", "business", kind="raw", content=payload,
                              format="pdf", mode="commit", registry=registry)
        assert mixed.committed == {"report_original": 1}
        original = port.list_report_originals(digest)[0]
        assert {origin["source"] for origin in original["origins"]} == {"东方财富", "manual"}
        assert len(original["origins"]) == 3 and port.read_report_file(digest) == payload
        with closing(sqlite3.connect(db)) as con, con:
            assert con.execute("SELECT name,last_at FROM sync_log").fetchall() == []
            con.execute("DROP TRIGGER reject_scan")
        requests.clear()
        detail, _ = execute(NEXT, start=DAY, end=NEXT)
        assert detail["status"] == "ok" and detail["rows"] == 0
        assert all(call["beginTime"] == DAY and call["endTime"] == NEXT for call in requests)
        assert [call["pageNo"] for call in requests if call["qType"] == 1] == [1, 2]
        detail, downloads = execute(NEXT, start=DAY, end=DAY, param_override={"info_code": FIRST})
        assert detail["rows"] == 0 and len(downloads) == 1
        detail, downloads = execute(NEXT, start=DAY, end=DAY,
                                    param_override={"info_code": "AP202612021832300000"})
        assert detail["stage"] == "source" and "未出现在" in detail["msg"] and not downloads
        with (patch.object(sync, "load_registry", return_value=registry),
              patch.object(sync, "MISSING_DIR", Path(folder) / "logs"),
              patch.object(eastmoney.requests, "get", side_effect=request)):
            assert sync.main(["--only", "report_original", "--start", DAY, "--end", DAY,
                              "--param", "info_code=AP202612021832300000"]) == 1
        empty = True
        detail, downloads = execute("2026-12-12")
        assert detail["status"] == "无新增" and not downloads
        assert requests[-1]["beginTime"] == requests[-1]["endTime"] == "2026-12-12"
        with closing(sqlite3.connect(db)) as con, con:
            assert con.execute("SELECT name,last_at FROM sync_log").fetchone()[0] == "report_original"


def test_research_and_financial_sync_share_bound_db_without_metadata_crossing():
    with TemporaryDirectory() as folder:
        db = Path(folder) / "combined.sqlite"
        registry = registration.load_registry(targets={"business": db})
        payload = _fixture()
        calls = []

        def vix(**kwargs):
            assert "dry_run" not in kwargs
            with connection(readonly=True) as con:
                calls.append(con.execute("PRAGMA database_list").fetchone()[2])
            return pd.Series([12.0], index=pd.to_datetime([DAY]))

        from dataclasses import replace
        registry = replace(registry, sources={**registry.sources, "vix": replace(registry.sources["vix"], fetch=vix)})
        assert sync.run(only=["vix"], registry=registry, today=DAY, force=True).iloc[0]["rows"] == 1
        assert Path(calls[0]).resolve() == db.resolve()
        preview = sync.run(only=["vix"], registry=registry, today=DAY, force=True, dry_run=True)
        assert preview.iloc[0]["status"] == "dry" and len(calls) == 2
        port = DataPort(db)
        with closing(sqlite3.connect(db)) as con, con:
            before = con.execute("SELECT * FROM sync_log").fetchall()
        result = intake.submit("research", "business", kind="raw", content=PdfInput(payload),
                               format="pdf", mode="commit", registry=registry)
        assert result.committed == {"report_original": 1}
        assert port.list_report_originals(sha256(payload).hexdigest())
        with closing(sqlite3.connect(db)) as con, con:
            assert con.execute("SELECT * FROM sync_log").fetchall() == before

        assert set(REPORT_TABLES) <= set(port.tables())
        digest = sha256(payload).hexdigest()
        assert len(port.read("report_original", sha256=digest)) == 1
        assert port.read_report_file(digest) == payload
        assert {row["table"] for row in freshness(today=DAY, path=db)} >= set(REPORT_TABLES)
        assert {row["table"] for row in data_health(DAY, path=db)} >= set(REPORT_TABLES)
        sync.run(only=["vix"], registry=registry, today=DAY, force=True)
        with closing(sqlite3.connect(db)) as con, con:
            assert dict(con.execute("SELECT name,n_rows FROM metadata WHERE name LIKE 'report_%'")) == {
                "report_original": 1}
            assert not con.execute("SELECT 1 FROM sqlite_master WHERE name='report_page'").fetchone()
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
        from datahub.sources.reports.originals import original_directory

        (original_directory(db) / f"{digest}.pdf").write_bytes(b"corrupt")
        assert set(port.check()["document_state"].dropna()) == {"hash_mismatch"}

def test_research_scans_every_segment_and_preserves_existing_sync_log():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        for legacy_columns in (False, True):
            db = root / f"business-{legacy_columns}.sqlite"
            registry = registration.load_registry(targets={"business": db})
            with closing(sqlite3.connect(db)) as con, con:
                extra = ", scanned_through TEXT, pending_from TEXT" if legacy_columns else ""
                con.execute(f"CREATE TABLE sync_log(name TEXT PRIMARY KEY, last_at TEXT{extra})")
                con.execute("INSERT INTO sync_log(name,last_at) VALUES ('vix','2001-01-02')")
                if legacy_columns:
                    con.execute("INSERT INTO sync_log VALUES ('report_original','old','retired-value',NULL)")
            windows = []
            fail_second = True

            def request(url, **kwargs):
                if "reportapi" not in url:
                    return _response(body=_fixture())
                params = kwargs["params"]
                windows.append((params["beginTime"], params["endTime"]))
                if fail_second and params["beginTime"] == "2026-12-08":
                    raise ValueError("fixture later segment failed")
                data = [_item(FIRST)] if params["qType"] == 1 and params["beginTime"] == "2026-12-01" else []
                return _response(data, TotalPage=int(bool(data)))

            with (patch.object(eastmoney.requests, "get", side_effect=request),
                  patch.object(sync, "MISSING_DIR", root / "logs")):
                def run():
                    return sync.run(start="2026-12-01", end="2026-12-09", only=["report_original"],
                                    today="2026-12-09", registry=registry).iloc[0]

                assert run()["stage"] == "source"
                assert not DataPort(db).list_report_originals(sha256(_fixture()).hexdigest())
                fail_second = False
                windows.clear()
                result = run()
                assert result["status"] == "ok" and result["rows"] == 1
                assert windows == [("2026-12-01", "2026-12-07")] * 3 + [("2026-12-08", "2026-12-09")] * 3
                assert run()["rows"] == 0

            with closing(sqlite3.connect(db)) as con:
                assert con.execute("SELECT last_at FROM sync_log WHERE name='vix'").fetchone() == ("2001-01-02",)
                assert con.execute("SELECT COUNT(*) FROM report_original").fetchone() == (1,)
                assert not con.execute("SELECT 1 FROM sqlite_master WHERE name='report_page'").fetchone()
                assert len(con.execute("PRAGMA table_info(sync_log)").fetchall()) == (4 if legacy_columns else 2)
                if legacy_columns:
                    assert con.execute("SELECT scanned_through FROM sync_log WHERE name='report_original'").fetchone() == ("retired-value",)


def test_research_same_filename_different_content():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        db = root / "business.sqlite"
        registry = registration.load_registry(targets={"business": db})
        pdf = root / "same.pdf"
        original = _fixture()
        for payload in (original, original + b"\n"):
            pdf.write_bytes(payload)
            result = intake.submit_file("research", pdf, load=True, registry=registry)
            assert result.written_rows == 1
            digest = sha256(payload).hexdigest()
            assert (originals.original_directory(db) / f"{digest}.pdf").read_bytes() == payload
        assert len(DataPort(db).list_report_originals()) == 2


def test_research_sync_honors_report_dir_and_reserves_dry_run():
    with TemporaryDirectory() as folder:
        root = Path(folder)
        db = root / "custom.sqlite"
        store = root / "pdf-override"
        registry = registration.load_registry(targets={"business": db})
        payload = _fixture()

        def request(url, **kwargs):
            if "reportapi" not in url:
                return _response(body=payload)
            if kwargs["params"]["qType"] == 1:
                return _response([_item(FIRST)], TotalPage=1)
            return _response([], TotalPage=0)

        with (patch.dict("os.environ", {"DATAHUB_REPORT_DIR": str(store)}),
              patch.object(eastmoney.requests, "get", side_effect=request) as get):
            options = dict(only=["report_original"], today=DAY, registry=registry)
            try:
                sync.run(**options, param_override={"dry_run": "false"})
            except ValueError as exc:
                assert "--dry-run" in str(exc)
            else:
                raise AssertionError("mode override should be rejected")
            get.assert_not_called()
            detail = sync.run(**options, dry_run=True).iloc[0]
            assert detail["status"] == "dry" and detail["rows"] == 1
            assert not db.exists() and not store.exists()
            detail = sync.run(**options).iloc[0]
            assert detail["committed"] == {"report_original": 1}
            digest = sha256(payload).hexdigest()
            assert (store / f"{digest}.pdf").read_bytes() == payload
            assert DataPort(db).read_report_file(digest) == payload
