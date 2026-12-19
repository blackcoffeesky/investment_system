from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import pandas as pd

from datahub import check, pipeline, sync as update
from datahub.core import conn
from datahub.registration import load_registry
from datahub.sources.feeds import fuyao


DAY = "2024-06-04"


def _run(registry):
    return update.run(start=DAY, end=DAY, only=["stock_daily"], today=DAY,
                      registry=registry).iloc[0]


def _seed(db):
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("CREATE TABLE stock_daily(code TEXT,date TEXT,close REAL,PRIMARY KEY(code,date))")
        con.execute("INSERT INTO stock_daily VALUES ('sh600000','2024-06-03',10)")


def test_stock_daily_uses_caller_window_and_filters_extra_source_rows():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        db = root / "stock.sqlite"
        _seed(db)
        registry = load_registry(targets={"business": db})
        gap = pd.DataFrame({"code": ["sz000001", "sz000001"], "date": [DAY, "2024-06-05"],
                            "close": [11.5, 12.0]})
        with (patch.object(fuyao, "stock_daily_backfill", return_value=gap) as backfill,
              patch.object(fuyao, "stock_daily_delta") as delta):
            report = _run(registry)
        backfill.assert_called_once_with(start=DAY, end=DAY, strict=True)
        delta.assert_not_called()
        assert report["status"] == "ok" and report["rows"] == 1
        with closing(sqlite3.connect(db)) as con:
            assert con.execute("SELECT date FROM stock_daily WHERE code='sz000001'").fetchall() == [(DAY,)]


def test_stock_daily_rejection_and_commit_failure_preserve_business_rows_and_sync():
    class RejectDataCommit(sqlite3.Connection):
        rejected = False

        def commit(self):
            if self.in_transaction and self.execute("SELECT 1 FROM stock_daily WHERE close=17").fetchone():
                assert any(row[1] == "volume" for row in self.execute("PRAGMA table_info(stock_daily)"))
                self.rejected = True
                raise sqlite3.OperationalError("fixture stock_daily data commit rejected")
            super().commit()

    with TemporaryDirectory() as directory:
        root = Path(directory)
        db = root / "stock.sqlite"
        _seed(db)
        registry = load_registry(targets={"business": db})
        with patch.object(update, "MISSING_DIR", root / "logs"):
            # Initialize normal metadata and synchronous state with an accepted response.
            seed = pd.DataFrame({"code": ["sh600000"], "date": ["2024-06-03"], "close": [10.0]})
            fetch = Mock(__name__="stock_daily_sync", return_value=seed)
            source = replace(registry.sources["stock_daily"], fetch=fetch)
            registry = replace(registry, sources={**registry.sources, source.id: source})
            assert _run(registry)["rows"] == 1

        def snapshot():
            with closing(sqlite3.connect(db)) as con:
                return tuple(con.execute(query).fetchall() for query in (
                    "SELECT code,date,close FROM stock_daily ORDER BY code,date",
                    "SELECT * FROM metadata WHERE name='stock_daily'",
                    "SELECT * FROM sync_log WHERE name='stock_daily'",
                ))

        before = snapshot()
        probe = pd.DataFrame({"code": ["sh600000"], "date": [DAY], "close": [17.0], "volume": [800]})
        invalid = (pd.concat([probe, probe]), probe.assign(code="600000"),
                   probe.assign(date="2024-06-05", close=float("inf")))
        with patch.object(update, "MISSING_DIR", root / "logs"):
            for content in invalid:
                fetch.return_value = content
                report = _run(registry)
                assert report["stage"] == "validate" and report["rows"] == 0 and report["committed"] == {}
                assert snapshot() == before

            fetch.return_value = probe
            connections = []
            def connect(path):
                con = sqlite3.connect(path, factory=RejectDataCommit)
                connections.append(con)
                return con

            # Remove a nullable column to exercise rollback of writer-side schema changes.
            with closing(sqlite3.connect(db)) as con, con:
                con.execute("ALTER TABLE stock_daily DROP COLUMN volume")
            with (patch.object(update, "connect", side_effect=connect),
                  patch.object(update.write, "ensure_tables", return_value=[])):
                failed = _run(registry)
            assert len(connections) == 1 and connections[0].rejected
            assert failed["stage"] == "data" and "fixture stock_daily data commit rejected" in failed["msg"]
            assert failed["rows"] == 0 and failed["committed"] == {}
            assert snapshot() == before
            with closing(sqlite3.connect(db)) as con:
                assert all(row[1] != "volume" for row in con.execute("PRAGMA table_info(stock_daily)"))
