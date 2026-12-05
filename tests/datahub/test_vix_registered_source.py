"""Registered VIX and scheduled update use the same FRED declaration."""

from contextlib import closing
from dataclasses import replace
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
from datahub import sync as update
from datahub.sources.api.fred import fred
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
        registry = registration.load_registry(targets={"business": independent_path})
        scheduled_source = registry.sources["vix"]
        prior_source = replace(scheduled_source, fetch=fred, params={"series_id": "VIXCLS"})

        incoming = pd.DataFrame({"VIXCLS": [12.0, 13.0, 14.0]},
                                index=pd.to_datetime(["2024-06-03", "2024-06-04", "2024-07-01"]))
        empty = incoming.iloc[:0]
        scenarios = (RuntimeError("fixture source failed"), incoming, incoming, empty)
        reports = []
        for path, source in ((legacy_path, prior_source), (scheduled_path, scheduled_source)):
            state = []
            with (patch.object(update, "connect", side_effect=lambda: sqlite3.connect(path)),
                  patch.object(update, "load_registry", return_value=replace(registry, sources={"vix": source}, plans={"vix": registry.plans["vix"]})),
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


def test_vix_shared_pipeline_validation_cutoff_and_commit_failure():
    from unittest.mock import Mock

    from datahub import pipeline
    from datahub.intake import submit

    with TemporaryDirectory() as directory:
        root = Path(directory)
        db = root / "daily.sqlite"
        registry = registration.load_registry(targets={"business": db})
        dataset = registry.datasets["vix"]
        valid = pd.Series([12.0, 14.0], index=pd.to_datetime(["2024-06-03", "2024-07-01"]))
        invalid = valid.copy()
        invalid.iloc[-1] = float("inf")
        fetch = Mock(__name__="fred", return_value=invalid)
        validate, write_table = dataset.validate, dataset.write_table
        assert validate is not None and write_table is not None
        validated, writer = Mock(wraps=validate), Mock(wraps=write_table)
        registry = replace(registry,
                           datasets={**registry.datasets, "vix": replace(dataset, validate=validated, write_table=writer)},
                           sources={**registry.sources, "vix": replace(registry.sources["vix"], fetch=fetch)})

        def daily(**kwargs):
            return update.run(**PARAMS, only=["vix"], today=PARAMS["end"], force=True,
                              registry=registry, **kwargs).iloc[0]

        def independent(content, mode):
            return submit("vix", "business", kind="standard", content=content,
                          mode=mode, provenance={}, registry=registry)

        with (patch.object(update, "MISSING_DIR", root / "logs"),
              patch.object(pipeline, "execute", wraps=pipeline.execute) as execute):
            assert daily()["stage"] == "validate"
            try:
                independent(invalid, "commit")
            except IntakeError as exc:
                assert exc.stage == "validate"
            else:
                raise AssertionError("invalid VIX accepted")
            writer.assert_not_called()
            fetch.return_value = valid
            assert daily(dry_run=True)["rows"] == 2
            assert daily()["committed"] == {"vix": 1}
            assert len(independent(valid, "preview").changes["vix"]) == 1
            assert independent(valid, "commit").written == {"vix": 1}
            assert independent(valid, "commit").written == {"vix": 0}
            assert [call.kwargs["mode"] for call in execute.call_args_list] == [
                "daily", "commit", "daily", "preview", "commit", "commit"]
            assert validated.call_count == 6 and writer.call_count == 2

        fetch.return_value = valid.iloc[-1:]
        before = _snapshot(db)
        with patch.object(update, "_mark_synced", wraps=update._mark_synced) as mark:
            filtered = daily()
        assert filtered["status"] == "ok" and filtered["committed"] == {"vix": 0}
        mark.assert_called_once()
        assert _snapshot(db)[:2] == before[:2]

        class RejectCommit(sqlite3.Connection):
            rejected = False

            def commit(self):
                if self.in_transaction and not self.rejected:
                    self.rejected = True
                    raise sqlite3.OperationalError("fixture VIX commit rejected")
                super().commit()

        fetch.return_value = valid * 2
        before = _snapshot(db)
        with (patch.object(update, "MISSING_DIR", root / "logs"),
              patch.object(update, "connect", side_effect=lambda path: sqlite3.connect(path, factory=RejectCommit))):
            failed = daily()
        assert failed["stage"] == "data" and "fixture VIX commit rejected" in failed["msg"]
        assert failed["rows"] == 0 and failed["committed"] == {}
        assert _snapshot(db) == before
