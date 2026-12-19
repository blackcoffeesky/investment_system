"""Fetch progress follows the requested window and committed source results."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pandas as pd

from datahub import registration, sync
from datahub.port import DataPort
from service.ops.context import ServiceBag
from service.ops.manager import Manager
from service.ops.states.data import FetchState


def test_fetch_replays_a_partially_committed_window():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        db = root / "data.sqlite"
        registry = registration.load_registry(targets={"business": db})
        requests = []
        fail = False

        def vix(*, start, end, table, **kwargs):
            requests.append((table, start, end))
            return pd.Series([12.0], index=pd.to_datetime([end]))

        def usdcny(*, start, end, table, **kwargs):
            requests.append((table, start, end))
            if fail:
                raise ValueError("fixture source failed after VIX commit")
            return pd.Series([7.0], index=pd.to_datetime([end]))

        sources = {name: replace(registry.sources[name], fetch=fetch)
                   for name, fetch in (("vix", vix), ("usdcny", usdcny))}
        registry = replace(registry, sources=sources, plans={name: replace(registry.plans[name], coverage_kind="") for name in sources})
        port = DataPort(db)
        manager = Manager([FetchState()], ServiceBag({"datahub": port}), db_path=root / "ops.sqlite")

        def execute(day, only=None):
            manager.store.set_status("fetch", "pending")
            with patch("service.ops.states.data._business_date", return_value=day) as clock:
                result = manager.run(only=only)["fetch"]
                clock.assert_called_once_with()
            return result

        with (patch("datahub.registration.load_registry", return_value=registry),
              patch.object(sync, "MISSING_DIR", root / "logs"),
              patch.object(port, "data_health", return_value=[])):
            assert execute("2026-12-03")["status"] == "done"
            assert requests[-2:] == [(name, "2026-12-03", "2026-12-03") for name in sources]
            fail = True
            assert execute("2026-12-04")["status"] == "warned"
            progress = manager.store.fetch_progress()
            assert progress["confirmed_end"] == "2026-12-03" and progress["request"]["completed"] is False
            assert "2026-12-04" in port.read("vix").index.astype(str)
            fail = False
            assert execute("2026-12-05")["status"] == "done"
            assert requests[-2:] == [(name, "2026-12-03", "2026-12-05") for name in sources]
            completed = manager.store.fetch_progress()
            assert completed["confirmed_end"] == "2026-12-05"
            port.run_update(start="2026-12-01", only=["vix"])
            port.run_update(end="2026-12-06", only=["vix"], dry_run=True)
            assert manager.store.fetch_progress() == completed
            assert requests[-2:] == [("vix", "2026-12-01", "2026-12-01"),
                                     ("vix", "2026-12-06", "2026-12-06")]
            assert execute("2026-12-06")["status"] == "done"
            assert requests[-2:] == [(name, "2026-12-05", "2026-12-06") for name in sources]
            assert execute("2026-12-07", only=["fetch"])["status"] == "done"
            directed = manager.store.fetch_progress()
            assert directed["confirmed_end"] == "2026-12-06" and directed["request"]["mode"] == "directed"
            manager.store.record_fetch({"run_id": "old", "mode": "regular",
                                        "start": "2026-12-02", "end": "2026-12-03"}, True)
            assert manager.store.fetch_progress()["confirmed_end"] == "2026-12-06"

def test_first_failed_fetch_restarts_from_next_business_date():
    with TemporaryDirectory() as directory:
        from service.ops.store import OpsStore

        store = OpsStore(Path(directory) / "ops.sqlite")
        first = store.record_fetch({"run_id": "first", "mode": "regular",
                                    "start": "2026-12-06", "end": "2026-12-06"}, None)
        store.record_fetch(first, False)
        assert "confirmed_end" not in store.fetch_progress()
        second = store.record_fetch({"run_id": "second", "mode": "regular",
                                     "start": "2026-12-06", "end": "2026-12-07"}, None)
        assert second["start"] == second["end"] == "2026-12-07"
        store.record_fetch(second, True)
        assert store.fetch_progress()["confirmed_end"] == "2026-12-07"


def test_oversized_research_is_nonblocking_but_network_failure_is_incomplete():
    import requests

    from datahub.sources.reports import eastmoney
    from tests.datahub.test_research_fetch import FIRST, SECOND, _item, _response
    from tests.datahub.test_pdf_text import _fixture

    third = "AP202612021832307211"
    codes = [FIRST, SECOND, third]
    body = _fixture()
    with TemporaryDirectory() as directory:
        root = Path(directory)
        db = root / "data.sqlite"
        registry = registration.load_registry(targets={"business": db})
        registry = replace(registry, plans={"eastmoney_research": registry.plans["eastmoney_research"]})
        port = DataPort(db)
        manager = Manager([FetchState()], ServiceBag({"datahub": port}), db_path=root / "ops.sqlite")
        mode = "mixed"
        attempted = []

        def request(url, **kwargs):
            if "reportapi" in url:
                day = kwargs["params"]["endTime"]
                data = [_item(code, day) for code in codes] if kwargs["params"]["qType"] == 1 else []
                return _response(data, TotalPage=int(bool(data)))
            code = next(code for code in codes if code in url)
            attempted.append(code)
            if mode == "network" and code == SECOND:
                raise requests.Timeout("fixture download timeout")
            if mode == "all" or code == SECOND:
                return _response(body=b"%PDF-" + bytes(len(body)))
            return _response(body=body if code == FIRST else body + b"\n")

        def execute(day):
            manager.store.set_status("fetch", "pending")
            attempted.clear()
            with patch("service.ops.states.data._business_date", return_value=day):
                return manager.run()["fetch"]

        with (patch("datahub.registration.load_registry", return_value=registry),
              patch.object(eastmoney.requests, "get", side_effect=request),
              patch.object(eastmoney, "MAX_PDF_BYTES", len(body) + 1),
              patch.object(sync, "MISSING_DIR", root / "logs"),
              patch.object(port, "data_health", return_value=[])):
            result = execute("2026-12-03")
            assert result["status"] == "warned" and SECOND in result["text"]
            assert attempted == codes and len(port.list_report_originals()) == 2
            assert manager.store.fetch_progress()["confirmed_end"] == "2026-12-03"
            mode = "all"
            result = execute("2026-12-04")
            assert result["status"] == "warned" and all(code in result["text"] for code in codes)
            assert attempted == codes and len(port.list_report_originals()) == 2
            assert manager.store.fetch_progress()["confirmed_end"] == "2026-12-04"
            mode = "network"
            result = execute("2026-12-05")
            assert result["status"] == "warned" and SECOND in result["text"]
            assert attempted == codes[:2]
            progress = manager.store.fetch_progress()
            assert progress["confirmed_end"] == "2026-12-04"
            assert progress["request"]["completed"] is False


def test_incomplete_research_never_advances_service_or_sync_log():
    import sqlite3
    from contextlib import closing
    from datahub.sources.reports import eastmoney
    from tests.datahub.test_research_fetch import FIRST, SECOND, _item, _response

    with TemporaryDirectory() as directory:
        root = Path(directory)
        db = root / "data.sqlite"
        registry = registration.load_registry(targets={"business": db})
        registry = replace(registry, plans={"eastmoney_research": registry.plans["eastmoney_research"]})
        port = DataPort(db)
        manager = Manager([FetchState()], ServiceBag({"datahub": port}), db_path=root / "ops.sqlite")
        mode = "empty"

        def request(url, **kwargs):
            assert "reportapi" in url  # All three modes must make zero PDF requests.
            params = kwargs["params"]
            if params["qType"] != 1 or mode == "empty":
                return _response([])
            day = params["endTime"]
            if mode == "broken":
                if params["pageNo"] == 1:
                    items = [_item(FIRST, day), _item(SECOND, day)]
                    return _response(items, hits=3, TotalPage=2)
                return _response([], hits=3, TotalPage=2, pageNo=2)
            return _response([{**_item(FIRST, day), "industryCode": "99999", "industryName": "未映射行业"},
                              {**_item(SECOND, day), "industryCode": "1250", "industryName": "煤炭开采"}])

        def execute(day):
            manager.store.set_status("fetch", "pending")
            with patch("service.ops.states.data._business_date", return_value=day):
                return manager.run()["fetch"]

        def log_time():
            with closing(sqlite3.connect(db)) as con:
                return con.execute("SELECT last_at FROM sync_log WHERE name='report_original'").fetchone()[0]

        with (patch("datahub.registration.load_registry", return_value=registry),
              patch.object(eastmoney, "_LIST_PAGE_SIZE", 2),
              patch.object(eastmoney.requests, "get", side_effect=request),
              patch.object(sync, "MISSING_DIR", root / "logs"),
              patch.object(port, "data_health", return_value=[])):
            assert execute("2026-12-03")["status"] == "done"
            assert manager.store.fetch_progress()["confirmed_end"] == "2026-12-03"
            before = log_time()
            mode = "broken"
            assert execute("2026-12-04")["status"] != "done"
            progress = manager.store.fetch_progress()
            assert progress["confirmed_end"] == "2026-12-03" and not progress["request"]["completed"]
            assert log_time() == before
            mode = "excluded"
            assert execute("2026-12-05")["status"] == "done"  # Review is not a Service warning.
            assert manager.store.fetch_progress()["confirmed_end"] == "2026-12-05"
            assert port.list_report_originals() == []
