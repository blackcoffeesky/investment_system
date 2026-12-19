"""Replay automatic Service fetching against a real local DataPort and SQLite."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pandas as pd

from datahub import registration, sync
from datahub.check import backfill
from datahub.port import DataPort
from service.ops.context import ServiceBag
from service.ops.manager import Manager
from service.ops.states.data import FetchState


def test_stock_gap_scope_ignores_fetch_cursor_and_never_confirms_partial_response():
    dates = ["2026-09-30", "2026-10-01", "2026-12-29", "2026-12-30", "2026-12-31"]
    with TemporaryDirectory() as directory:
        root = Path(directory)
        db = root / "data.sqlite"
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("CREATE TABLE stock_daily(code TEXT,date TEXT,close REAL,PRIMARY KEY(code,date))")
            # An apparent cross-sectional hole must not be asserted without a trading roster.
            con.executemany("INSERT INTO stock_daily VALUES ('sh600000',?,10)",
                            [(dates[1],), (dates[2],)])
        registry = registration.load_registry(targets={"business": db})
        expected = registry.sources["stock_daily"]
        use_full = False
        requests = []

        def fetch(*, start, end, table, missing_dates, today_snapshot, **kw):
            requests.append((start, end, missing_dates, today_snapshot))
            received = list(missing_dates) if use_full else [dates[0], dates[-1]]
            return pd.DataFrame({"code": ["sh600000"] * len(received), "date": received,
                                 "close": [12.0] * len(received)})

        fixture = replace(registry, sources={expected.id: replace(expected, fetch=fetch)},
                          plans={expected.id: registry.plans[expected.id]})
        port = DataPort(db)
        manager = Manager([FetchState()], ServiceBag({"datahub": port}), db_path=root / "ops.sqlite")
        old = manager.store.record_fetch({"run_id": "old", "mode": "regular",
                                          "start": "2026-12-29", "end": "2026-12-29"}, None)
        manager.store.record_fetch(old, True)

        def execute():
            manager.store.set_status("fetch", "pending")
            return manager.run()["fetch"]

        def calendar(lo, hi, *, market, strict):
            assert strict and lo == dates[0]
            return pd.DatetimeIndex([d for d in dates if lo <= d <= hi])

        with (patch("datahub.registration.load_registry", return_value=fixture),
              patch("service.ops.states.data._business_date", return_value=dates[-1]),
              patch.object(backfill, "_as_now", return_value=pd.Timestamp("2026-12-31 21:00", tz="Asia/Shanghai")),
              patch.object(backfill, "trading_days", side_effect=calendar),
              patch.object(sync, "MISSING_DIR", root / "logs")):
            before = db.read_bytes()
            plan = port.plan_fetch_gaps(end=dates[-1])
            assert db.read_bytes() == before
            scope = plan.sources["stock_daily"]
            assert "未确认" in scope.partial and not scope.unknown
            assert scope.missing == tuple(("stock_daily", d) for d in (dates[0], dates[3], dates[4]))
            assert execute()["status"] == "warned"
            assert requests[-1] == (dates[0], dates[4], (dates[0], dates[3], dates[4]), dates[4])
            with closing(sqlite3.connect(db)) as con:
                assert con.execute("SELECT 1 FROM sync_log WHERE name='stock_daily'").fetchone() is None
            use_full = True
            assert execute()["status"] == "done"
            assert requests[-1] == (dates[3], dates[3], (dates[3],), "")
            assert execute()["status"] == "done"
            assert len(requests) == 2  # Completeness is rechecked from SQLite, not the last cursor.


def test_calendar_failure_is_unknown_and_skips_old_cursor_fallback():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "data.sqlite"
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("CREATE TABLE stock_daily(code TEXT,date TEXT,close REAL)")
        registry = registration.load_registry(targets={"business": db})
        fixture = replace(registry, plans={"stock_daily": registry.plans["stock_daily"]})
        with patch.object(backfill, "trading_days", side_effect=RuntimeError("fixture unavailable")):
            result = backfill.plan(db, fixture, end="2026-12-15")
        assert not result.sources["stock_daily"].window
        assert "fixture unavailable" in result.sources["stock_daily"].unknown


def test_unreleased_periods_and_pre_close_are_excluded():
    cn = pd.Timestamp("2026-12-31 10:00", tz="Asia/Shanghai")
    with patch.object(backfill, "trading_days", side_effect=lambda lo, hi, **_: pd.date_range(lo, hi)):
        assert backfill._periods("D", "CN", 0, "2026-12-30", cn) == [("2026-12-30", "2026-12-30")]
    assert backfill._periods("M", "NONE", 8, "2026-10-01", cn)[-1][1] == "2026-11-30"
    jan = pd.Timestamp("2027-01-07 21:00", tz="Asia/Shanghai")
    assert backfill._periods("M", "NONE", 8, "2026-10-01", jan)[-1][1] == "2026-11-30"
