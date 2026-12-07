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
        registry = replace(registry, sources=sources, plans={name: registry.plans[name] for name in sources})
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
