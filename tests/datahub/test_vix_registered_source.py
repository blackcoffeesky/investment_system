"""Registered VIX and scheduled update use the same FRED declaration."""

from contextlib import closing
from pathlib import Path
from shutil import copyfile
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pandas as pd

from datahub import registration
from datahub.core.schema import DATA_DDL
from datahub.fin import update
from datahub.fin.sources.other import fred
from datahub.intake import IntakeError, run_source

PARAMS = {"start": "2024-06-01", "end": "2024-06-30"}


def _snapshot(path):
    with closing(sqlite3.connect(path)) as db:
        return tuple(db.execute(query).fetchall() for query in (
            "SELECT * FROM vix ORDER BY date", "SELECT * FROM metadata ORDER BY name",
            "SELECT * FROM sync_log ORDER BY name",
        ))


def test_vix_registration_preserves_update_and_supports_independent_run():
    from pandas_datareader import data

    subprocess.run(
        [sys.executable, "-c", "from datahub.sources.api.fred import DECLARATIONS; "
         "assert any(source.id == 'vix' for _, source in DECLARATIONS)"],
        cwd=Path(__file__).resolve().parents[2], check=True, timeout=20,
    )
    with TemporaryDirectory() as directory:
        root = Path(directory)
        baseline = root / "baseline.sqlite"
        with closing(sqlite3.connect(baseline)) as db, db:
            db.executescript(DATA_DDL)
            db.execute("CREATE TABLE vix(date TEXT PRIMARY KEY, value REAL)")
            db.execute("INSERT INTO vix VALUES ('2024-06-03', 11), ('2024-05-31', 9)")
            db.execute("INSERT INTO metadata(name,freq,market,lag_days,note) VALUES ('vix','D','US',2,'FRED')")
            db.execute("INSERT INTO sync_log VALUES ('vix', 'before')")

        paths = [root / f"{kind}.sqlite" for kind in ("legacy", "scheduled", "independent")]
        for path in paths:
            copyfile(baseline, path)
        legacy_path, scheduled_path, independent_path = paths
        prior_source = update.Source("vix", fred, {"series_id": "VIXCLS"}, note="FRED")
        scheduled_source = next(source for source in update.SOURCES if source.table == "vix")
        registry = registration.load_registry(targets={"business": independent_path})
        assert scheduled_source.func is registry.sources["vix"].fetch
        assert scheduled_source.params == registry.sources["vix"].params

        incoming = pd.DataFrame({"VIXCLS": [12.0, 13.0, 14.0]},
                                index=pd.to_datetime(["2024-06-03", "2024-06-04", "2024-07-01"]))
        empty = incoming.iloc[:0]
        scenarios = (RuntimeError("fixture source failed"), incoming, incoming, empty)
        reports = []
        for path, source in ((legacy_path, prior_source), (scheduled_path, scheduled_source)):
            state = []
            with (patch.object(update, "connect", side_effect=lambda: sqlite3.connect(path)),
                  patch.object(update, "SOURCES", [source]),
                  patch.object(update, "MISSING_DIR", root / path.stem),
                  patch.object(update, "_mark_synced", wraps=update._mark_synced) as mark_synced,
                  patch.object(data, "DataReader", side_effect=scenarios) as reader):
                for response, sync_calls in zip(scenarios, (0, 1, 2, 2)):
                    before = _snapshot(path)
                    report = update.run(**PARAMS, only=["vix"], today=PARAMS["end"], force=True)
                    after = _snapshot(path)
                    assert mark_synced.call_count == sync_calls
                    changed_sync = before[2] != after[2]
                    if isinstance(response, Exception) or response.empty:
                        assert before[:1] == after[:1] and not changed_sync
                    else:
                        assert after[2][0][0] == "vix" and pd.Timestamp(after[2][0][1])
                    state.append((report, after[:2], changed_sync))
                assert reader.call_count == len(scenarios)
                for call in reader.call_args_list:
                    assert call.args == ("VIXCLS", "fred") and call.kwargs == PARAMS
            reports.append(state)

        for (old, old_values, _), (new, new_values, _) in zip(*reports):
            pd.testing.assert_frame_equal(old, new, check_exact=True)
            assert old_values == new_values
        assert [report.iloc[0]["status"] for report, *_ in reports[1]] == ["失败", "ok", "ok", "跳过"]
        assert [report.iloc[0]["rows"] for report, *_ in reports[1]] == [0, 2, 2, 0]
        assert reports[1][0][0].iloc[0]["stage"] == "source"
        assert reports[1][1][2]

        with patch.object(data, "DataReader", side_effect=scenarios) as reader:
            before = _snapshot(independent_path)
            try:
                run_source("vix", "business", params=PARAMS, registry=registry, mode="commit")
            except IntakeError as exc:
                assert exc.stage == "fetch" and "fixture source failed" in str(exc)
            else:
                raise AssertionError("expected injected fetch failure")
            assert _snapshot(independent_path) == before
            results = [run_source("vix", "business", params=PARAMS, registry=registry, mode="commit")
                       for _ in range(3)]
            assert reader.call_count == len(scenarios)
        assert [result.written["vix"] for result in results] == [2, 0, 0]
        assert results[0].provenance["source_id"] == "vix"
        assert results[-1].data.empty
        final = _snapshot(independent_path)
        scheduled = _snapshot(scheduled_path)
        assert final[0] == scheduled[0]
        assert [row for row in final[1] if row[0] == "vix"] == [
            row for row in scheduled[1] if row[0] == "vix"
        ]
        assert final[2] == [("vix", "before")]
