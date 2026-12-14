from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import pandas as pd

from datahub import pipeline, sync as update
from datahub.registration import load_registry


DAY = "2024-06-01"
END = "2024-06-30"
DATES = pd.Index([DAY, "2024-06-02", "2024-07-01"], name="observation")
CAP = ("total_shares", "total_mktcap")


def _seed(path):
    with closing(sqlite3.connect(path)) as con, con:
        for table in ("usdcny", *CAP):
            con.execute(f'CREATE TABLE "{table}" (date TEXT PRIMARY KEY,value REAL)')
            con.execute(f'INSERT INTO "{table}" VALUES (?, 1)', (DAY,))
        con.execute("CREATE TABLE csi_all(date TEXT PRIMARY KEY, close REAL, amount REAL, turnover REAL)")
        con.execute("INSERT INTO csi_all VALUES (?, 1, 42, 43)", (DAY,))


def _registry(path, key, fetch):
    registry = load_registry(targets={"business": path})
    source = replace(registry.sources[key], fetch=fetch)
    return replace(registry, sources={**registry.sources, key: source})


def _run(registry, table, **kwargs):
    return update.run(start="2024-05-01", end=END, today=END, only=[table],
                      force=True, registry=registry, **kwargs).iloc[0].to_dict()


def _sync(con, table, *, commit=True):
    con.execute("INSERT OR REPLACE INTO sync_log VALUES (?, 'fixed')", (table,))
    if commit:
        con.commit()


def comparison():
    results = {}
    with TemporaryDirectory() as directory:
        root = Path(directory)
        seed = root / "seed.sqlite"
        _seed(seed)
        cases = (
            ("usdcny", ("usdcny",), pd.Series([7.1, float("nan"), 7.3], index=DATES)),
            ("csi_all", ("csi_all",), pd.DataFrame({"close": [10., float("nan"), 12.], "volume": [2., float("nan"), 4.]}, index=DATES)),
            ("stock_market_cap", CAP, pd.DataFrame(
                {CAP[0]: [3., float("nan"), 9.], CAP[1]: [float("nan"), 8., 10.]},
                index=pd.Index([DAY, "2024-05-01", "2024-07-01"]))),
        )
        with (patch.object(update, "MISSING_DIR", root / "logs"),
              patch.object(update, "_mark_synced", side_effect=_sync)):
            for key, tables, content in cases:
                db = root / f"{key}.sqlite"
                db.write_bytes(seed.read_bytes())
                fetch = Mock(__name__=key, return_value=content)
                registry = _registry(db, key, fetch)
                reports = [_run(registry, tables[-1], dry_run=True), _run(registry, tables[-1]),
                           _run(registry, tables[-1])]
                fetch.return_value = content.iloc[:0]
                reports.append(_run(registry, tables[-1]))
                with closing(sqlite3.connect(db)) as con:
                    rows = [con.execute(f'SELECT * FROM "{table}" ORDER BY date').fetchall() for table in tables]
                    meta = con.execute("SELECT * FROM metadata ORDER BY name").fetchall()
                    sync = con.execute("SELECT * FROM sync_log ORDER BY name").fetchall()
                results[key] = (reports, [call.kwargs for call in fetch.call_args_list], rows, meta, sync)
    return results


def test_auto_pipeline_keeps_rows_beyond_request_and_preserves_omitted_columns():
    with patch.object(pipeline, "execute", wraps=pipeline.execute) as execute:
        results = comparison()
    assert execute.call_count == 6
    assert results["usdcny"][2] == [[(DAY, 7.1), ("2024-07-01", 7.3)]]
    assert results["csi_all"][2] == [[(DAY, 10, 42, 43, 2), ("2024-07-01", 12, None, None, 4)]]
    assert results["stock_market_cap"][2] == [
        [(DAY, 3), ("2024-07-01", 9)],
        [("2024-05-01", 8), (DAY, 1), ("2024-07-01", 10)],
    ]
    for key, (reports, calls, _, _, _) in results.items():
        assert [report["status"] for report in reports] == ["dry", "ok", "ok", "跳过"]
        assert len(calls) == 4 and all(call["end"] == END for call in calls)
        assert reports[1]["rows"] == reports[2]["rows"] == (4 if key == "stock_market_cap" else 2)


def test_split_validates_all_targets_before_writes_and_keeps_first_commit():
    class RejectSecondCommit(sqlite3.Connection):
        rejected = False

        def commit(self):
            if (self.in_transaction and not self.rejected
                    and self.execute(f"SELECT 1 FROM {CAP[1]} WHERE value=8").fetchone()):
                self.rejected = True
                raise sqlite3.OperationalError("fixture second target commit rejected")
            super().commit()

    with TemporaryDirectory() as directory:
        root = Path(directory)
        db = root / "cap.sqlite"
        _seed(db)
        content = pd.DataFrame({CAP[0]: [3.], CAP[1]: [8.]}, index=[DAY])
        fetch = Mock(__name__="stock_market_cap", return_value=content.assign(**{CAP[1]: float("inf")}))
        registry = _registry(db, "stock_market_cap", fetch)
        connections = []

        def connect(path):
            con = sqlite3.connect(path, factory=RejectSecondCommit)
            connections.append(con)
            return con

        with patch.object(update, "MISSING_DIR", root / "logs"):
            invalid = _run(registry, CAP[1])
            assert invalid["stage"] == "validate" and invalid["committed"] == {}
            assert invalid["rows"] == 0 and CAP[1] in invalid["msg"]
            with closing(sqlite3.connect(db)) as con:
                assert con.execute(f"SELECT value FROM {CAP[0]}").fetchone() == (1,)
            fetch.return_value = content
            with patch.object(update, "connect", side_effect=connect):
                failed = _run(registry, CAP[1])
        assert connections[0].rejected
        assert failed["stage"] == "data" and "fixture second target commit rejected" in failed["msg"]
        assert failed["rows"] == 1 and failed["committed"] == {CAP[0]: 1}
        with closing(sqlite3.connect(db)) as con:
            assert con.execute(f"SELECT value FROM {CAP[0]}").fetchone() == (3,)
            assert con.execute(f"SELECT value FROM {CAP[1]}").fetchone() == (1,)
            assert con.execute("SELECT * FROM sync_log").fetchall() == []
            assert con.execute("SELECT end_date FROM metadata WHERE name=?", (CAP[0],)).fetchone() == (DAY,)
