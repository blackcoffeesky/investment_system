from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import pandas as pd

from datahub import pipeline, sync
from datahub.core.write import single_value_differences
from datahub.port import DataPort
from datahub.registration import IntakeOptions, load_registry
from service.ops.context import ServiceBag
from service.ops.manager import Manager
from service.ops.states.data import FetchState


def _series(first=1., second=2.):
    return pd.Series([first, second], index=pd.to_datetime(["2026-12-12", "2026-12-13"]))


def test_daily_comparison_zero_advances_service_but_empty_and_error_do_not():
    state: dict = {"series": _series(), "error": False}
    transactions = []
    def diff(con, frames):
        assert con.in_transaction and list(frames) == ["vix"]
        transactions.append(len(frames["vix"]))
        if state["error"]:
            raise ValueError("fixture comparison failed")
        return single_value_differences(con, frames, tolerance=0)

    with TemporaryDirectory() as directory:
        root = Path(directory)
        db = root / "data.sqlite"
        base = load_registry(targets={"business": db})
        dataset = replace(base.datasets["vix"], differences=diff, difference_modes=("daily",))
        fetch = Mock(__name__="fixture", side_effect=lambda **kwargs: state["series"])
        source = replace(base.sources["vix"], fetch=fetch)
        reg = load_registry(targets={"business": db}, datasets=(dataset,), sources=(source,), plans=(replace(base.plans["vix"], coverage_kind=""),))
        port = DataPort(db)
        manager = Manager([FetchState()], ServiceBag({"datahub": port}), db_path=root/"ops.sqlite")

        def run(day):
            manager.store.set_status("fetch", "pending")
            with patch("service.ops.states.data._business_date", return_value=day):
                manager.run()
            return manager.store.fetch_progress()

        def saved():
            with closing(sqlite3.connect(db)) as con:
                return (con.execute("SELECT * FROM vix ORDER BY date").fetchall(),
                        con.execute("SELECT * FROM sync_log").fetchall(),
                        con.execute("SELECT n_rows,start_date,end_date FROM metadata WHERE name='vix'").fetchone())

        def mark(con, table, *, commit=False):
            # Make sync progression observable independently of wall-clock resolution.
            count = manager.store.fetch_progress()["request"]["end"]
            con.execute("INSERT INTO sync_log VALUES(?,?) ON CONFLICT(name) DO UPDATE SET last_at=excluded.last_at",
                        (table, count))

        with (patch("datahub.registration.load_registry", return_value=reg),
              patch.object(sync, "MISSING_DIR", root/"logs"),
              patch.object(sync, "_mark_synced", side_effect=mark),
              patch.object(port, "data_health", return_value=[])):
            assert run("2026-12-13")["confirmed_end"] == "2026-12-13"
            rows, _, coverage = saved()
            assert rows == [("2026-12-12", 1.0), ("2026-12-13", 2.0)]
            assert run("2026-12-14")["confirmed_end"] == "2026-12-14"
            assert saved() == (rows, [("vix", "2026-12-14")], coverage)
            state["series"] = _series(second=3.)
            assert run("2026-12-15")["confirmed_end"] == "2026-12-15"
            assert saved()[0][-1] == ("2026-12-13", 3.0)
            state["error"] = True
            assert run("2026-12-16")["request"]["completed"] is False
            assert saved()[1] == [("vix", "2026-12-15")]
            state["error"] = False
            state["series"] = pd.Series(dtype=float)
            assert run("2026-12-17")["request"]["completed"] is False
            assert saved()[1] == [("vix", "2026-12-15")]
            assert transactions == [2, 2, 2, 2]


def test_comparison_and_commit_serialized_and_rollback_retries():
    class RejectCommit(sqlite3.Connection):
        reject = True
        def commit(self):
            if self.reject:
                assert self.in_transaction
                raise sqlite3.OperationalError("fixture final commit failed")
            super().commit()

    with TemporaryDirectory() as directory:
        db = Path(directory)/"data.sqlite"
        base = load_registry(targets={"business": db}).datasets["vix"]
        dataset = replace(base, difference_modes=("daily",))
        request = pipeline.Input("standard", _series())
        with closing(sqlite3.connect(db, factory=RejectCommit)) as con:
            try:
                pipeline.execute(dataset, con, request, mode="daily")
            except pipeline.IntakeError as exc:
                assert exc.committed == {} and "fixture final commit failed" in str(exc)
            else:
                raise AssertionError("failed commit was swallowed")
            with closing(sqlite3.connect(db)) as observer:
                assert observer.execute("SELECT name FROM sqlite_master WHERE name='vix'").fetchall() == []
            assert not con.in_transaction
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda i: pipeline.execute(dataset, db, request, mode="daily"), range(2)))
        assert sorted(r.written_rows for r in results) == [0, 2]
        assert sorted(len(r.changes["vix"]) for r in results) == [0, 2]


def test_independent_intake_can_opt_into_passthrough():
    with TemporaryDirectory() as directory:
        db = Path(directory)/"data.sqlite"
        base = load_registry(targets={"business": db}).datasets["vix"]
        dataset = replace(base, differences=None, intake=IntakeOptions(("standard",)))
        assert load_registry(targets={"business": db}, datasets=(dataset,), sources=()).intake_dataset("vix") == dataset
        request = pipeline.Input("standard", _series())
        preview = pipeline.execute(dataset, db, request, mode="preview")
        assert not db.exists() and len(preview.changes["vix"]) == 2
        assert pipeline.execute(dataset, db, request, mode="commit").written_rows == 2
        assert pipeline.execute(dataset, db, request, mode="commit").written_rows == 2


def test_selector_rejects_dropped_targets_and_preserves_default_input():
    base = load_registry().datasets["cn_money"]
    frames = {name: pd.DataFrame() for name in base.tables}
    assert pipeline.select_changes(base, None, frames, mode="daily") is frames
    mutation = replace(base, differences=lambda con, frames: {})
    try:
        pipeline.select_changes(mutation, None, frames, mode="preview")
    except ValueError as exc:
        assert "候选目标表" in str(exc)
    else:
        raise AssertionError("comparator dropped tables")
