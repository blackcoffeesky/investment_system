"""Independent WGC ETF intake regression."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import sqlite3

import pandas as pd
from openpyxl import Workbook

from datahub.core.schema import DATA_DDL

TABLE = "gold_etf_holdings"


def _fixture(root):
    raw = root / "wgc.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "Fund flows by month"
    for _ in range(5):
        sheet.append([None])
    sheet.append(["Date", "Gold", "Ounces", "Tonnes", "Value"])
    sheet.append(["2026-09-30", 1, 1, 101.0, 1])
    sheet.append(["2026-10-30", 1, 1, 102.0, 1])
    book.save(raw)
    book.close()
    baseline = root / "baseline.sqlite"
    with closing(sqlite3.connect(baseline)) as db, db:
        db.executescript(DATA_DDL)
        db.execute(f'CREATE TABLE {TABLE} (date TEXT PRIMARY KEY, value REAL)')
        db.execute(f"INSERT INTO {TABLE} VALUES ('2026-09-30', 99)")
        db.execute("INSERT INTO metadata(name,freq,start_date,end_date,n_rows) VALUES (?, 'M', '2026-09-30', '2026-09-30', 1)", (TABLE,))
        db.execute("INSERT INTO sync_log VALUES (?, 'sentinel')", (TABLE,))
    return raw, baseline


def _snapshot(path):
    with closing(sqlite3.connect(path)) as db:
        return tuple(db.execute(sql).fetchall() for sql in (
            f"SELECT * FROM {TABLE} ORDER BY date",
            "SELECT * FROM metadata ORDER BY name",
            "SELECT * FROM sync_log ORDER BY name",
        ))

from shutil import copyfile

from datahub import registration
from datahub.check import data_health
from datahub.intake import IntakeError, run_source, submit
from service.ops.store import OpsStore

DATASET = TABLE
TARGET = "business"


def test_wgc_three_inputs_share_preview_write_and_coverage():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        raw, baseline = _fixture(root)
        ops = root / "ops.sqlite"
        OpsStore(ops).set_status("fetch", "pending")
        ops_before = ops.read_bytes()
        outputs = []
        outcome = []
        standard = pd.Series([101.0, 102.0], index=pd.to_datetime(["2026-09-30", "2026-10-31"]))
        for kind in ("raw", "registered", "standard"):
            db = root / f"{kind}.sqlite"
            copyfile(baseline, db)
            registry = registration.load_registry(targets={TARGET: db})

            def no_op(mode):
                if kind == "registered":
                    return submit(DATASET, TARGET, kind="raw", content=raw.read_bytes(), format="xlsx",
                                  provenance={"origin": "bytes"}, mode=mode, registry=registry)
                return submit(DATASET, TARGET, kind=kind, content=raw if kind == "raw" else standard,
                              provenance={"origin": kind}, mode=mode,
                              format="xlsx" if kind == "raw" else None, registry=registry)

            before = db.read_bytes()
            preview = no_op("preview")
            assert db.read_bytes() == before
            assert len(preview.changes[TABLE]) == 2 and not preview.written.get(TABLE)
            result = no_op("commit")
            assert result.written[TABLE] == 2
            assert result.provenance == preview.provenance
            pd.testing.assert_frame_equal(preview.changes[TABLE], result.changes[TABLE], check_exact=True)
            repeat = no_op("commit")
            assert repeat.changes[TABLE].empty and not repeat.written.get(TABLE)
            rows, _, synced = _snapshot(db)
            assert rows == [("2026-09-30", 101.0), ("2026-10-31", 102.0)]
            assert synced == [(TABLE, "sentinel")]
            coverage = next(entry for entry in data_health(path=db) if entry["table"] == TABLE)
            assert coverage["actual"] == "2026-10-31"
            outputs.append(result)
            outcome.append(_snapshot(db))

        for result in outputs[1:]:
            pd.testing.assert_frame_equal(outputs[0].data, result.data, check_exact=True)
            pd.testing.assert_frame_equal(outputs[0].changes[TABLE], result.changes[TABLE], check_exact=True)
        assert outcome[0] == outcome[1] == outcome[2]
        assert all(outputs[i].provenance != outputs[j].provenance for i in range(3) for j in range(i))
        assert ops.read_bytes() == ops_before


def test_wgc_write_failure_rolls_back_business_rows_and_metadata():
    with TemporaryDirectory() as directory:
        raw, db = _fixture(Path(directory))
        with closing(sqlite3.connect(db)) as con:
            con.executescript("""
                CREATE TRIGGER reject_end BEFORE UPDATE ON metadata
                WHEN new.name = 'gold_etf_holdings' AND new.end_date = '2026-10-31'
                BEGIN SELECT RAISE(ABORT, 'metadata fixture rejected'); END;
            """)
        before = _snapshot(db)
        registry = registration.load_registry(targets={TARGET: db})
        try:
            submit(DATASET, TARGET, kind="raw", content=raw, format="xlsx",
                   provenance={"origin": "fixture"}, mode="commit", registry=registry)
        except IntakeError as exc:
            assert exc.stage == "write" and "metadata fixture rejected" in str(exc)
        else:
            raise AssertionError("expected write failure")
        assert _snapshot(db) == before


def test_wgc_web_upload_and_legacy_cli_use_registered_pipeline():
    import os
    import subprocess
    import sys

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from datahub import intake as cli
    from datahub.port import DataPort
    from datahub.web import routes

    with TemporaryDirectory() as directory:
        root = Path(directory)
        raw, baseline = _fixture(root)
        app = FastAPI()
        app.include_router(routes.router)
        cli_db = root / "cli.sqlite"
        copyfile(baseline, cli_db)
        original = registration.load_registry
        web_snapshots = []
        for kind, filename, blob in [
            ("raw", "wgc.xlsx", raw.read_bytes()),
            ("standard", "wgc.csv", b"date,value\n2026-09-30,101\n2026-10-31,102\n"),
        ]:
            web_db = root / f"web-{kind}.sqlite"
            copyfile(baseline, web_db)
            raw_dir = root / f"raw-{kind}"
            def bound_registry(*args, **kwargs):
                return original(targets={TARGET: web_db})
            with patch.object(registration, "load_registry", side_effect=bound_registry), \
                 patch.object(routes, "RAW_DIR", raw_dir), \
                 patch.object(cli, "CLEAN_DIR", root / f"clean-{kind}"), \
                 patch.object(cli, "submit", wraps=submit) as submitted, \
                 TestClient(app, follow_redirects=False) as client:
                before = web_db.read_bytes()
                for load in ("0", "1"):
                    response = client.post("/data/upload", data={"source": "wgc_etf", "load": load, "kind": kind},
                                           files={"file": (filename, blob)})
                    assert response.status_code in (200, 303), response.text
                    assert submitted.call_args.kwargs["provenance"]["origin"] == "manual_upload"
                    if load == "0":
                        assert web_db.read_bytes() == before
            web_snapshots.append(_snapshot(web_db))

        # Bind the subprocess before importing the legacy CLI under -m.
        (root / "sitecustomize.py").write_text(
            "from pathlib import Path\n"
            "from datahub import registration\n"
            "from datahub import intake as cli\n"
            "_original = registration.load_registry\n"
            f"registration.load_registry = lambda *a, **k: _original(targets={{'business': Path({str(cli_db)!r})}})\n"
            f"cli.CLEAN_DIR = Path({str(root / 'clean')!r})\n",
            encoding="utf8",
        )
        env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(root), str(Path(__file__).resolve().parents[2]))),
                   DATAHUB_TEST="1", PYTHONIOENCODING="utf8")
        before = cli_db.read_bytes()
        for mode in ("--dry-run", "--load"):
            result = subprocess.run([sys.executable, "-m", "datahub.intake", "wgc_etf", str(raw), mode],
                                    env=env, capture_output=True, encoding="utf8", timeout=30)
            assert result.returncode == 0, (result.stdout, result.stderr)
            if mode == "--dry-run":
                assert cli_db.read_bytes() == before
        port_db = root / "port.sqlite"
        copyfile(baseline, port_db)
        with patch.object(cli, "CLEAN_DIR", root / "clean-port"), patch.object(cli, "submit", wraps=submit) as submitted:
            assert DataPort(port_db).run_intake("wgc_etf", str(raw)).success
            assert submitted.call_args.kwargs["provenance"]["origin"] == "script"
        assert _snapshot(cli_db) == _snapshot(port_db) == web_snapshots[0] == web_snapshots[1]


def test_wgc_registry_and_processing_errors_identify_the_stage():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        raw, db = _fixture(root)
        registry = registration.load_registry(targets={TARGET: db})
        another = registration.load_registry(targets={TARGET: db})
        assert set(registry.datasets) == set(another.datasets)
        parser = registry.parsers["wgc_etf_xlsx"]
        try:
            registration.load_registry(targets={TARGET: db}, parsers=(parser, parser))
        except ValueError as exc:
            assert "wgc_etf_xlsx" in str(exc)
        else:
            raise AssertionError("duplicate parser ID accepted")
        try:
            registration.load_registry(targets={TARGET: db}, parsers=(registry.parsers["wgc_holdings_xlsx"],))
        except ValueError as exc:
            assert DATASET in str(exc)
        else:
            raise AssertionError("missing file parser accepted")
        ambiguous = registration.load_registry(
            targets={TARGET: db}, parsers=(*registry.parsers.values(), replace(parser, id="extra_xlsx")),
        )
        try:
            submit(DATASET, TARGET, kind="raw", content=raw, format="xlsx",
                   provenance={}, registry=ambiguous)
        except IntakeError as exc:
            assert exc.stage == "parse" and "parser_id" in str(exc)
        else:
            raise AssertionError("ambiguous parser silently selected")
        assert len(submit(DATASET, TARGET, kind="raw", content=raw, format="xlsx",
                          parser_id=parser.id, provenance={}, registry=ambiguous).data) == 2
        cases = [
            ("parse", lambda: submit(DATASET, TARGET, kind="raw", content=root / "absent.xlsx",
                                    format="xlsx", provenance={}, registry=registry)),
            ("validate", lambda: submit(DATASET, TARGET, kind="standard",
                                        content=pd.Series([float("nan")], index=pd.to_datetime(["2026-10-31"])),
                                        provenance={}, registry=registry)),
        ]
        before = db.read_bytes()
        for stage, operation in cases:
            try:
                operation()
            except IntakeError as exc:
                assert exc.stage == stage, (stage, exc)
            else:
                raise AssertionError(f"missing {stage} failure")
        assert db.read_bytes() == before


def test_wgc_csv_failure_reports_committed_rows_and_keeps_metadata():
    from contextlib import redirect_stderr, redirect_stdout
    from io import StringIO

    from datahub import intake as cli
    from datahub.port import DataPort

    with TemporaryDirectory() as directory:
        root = Path(directory)
        raw, db = _fixture(root)
        stdout, stderr = StringIO(), StringIO()

        def fail_after_commit(*args, **kwargs):
            rows, meta, sync = _snapshot(db)
            assert rows == [("2026-09-30", 101.0), ("2026-10-31", 102.0)]
            assert any(row[0] == TABLE and "2026-10-31" in row for row in meta)
            assert sync == [(TABLE, "sentinel")]
            raise PermissionError("fixture CSV rejected")

        with (patch.object(cli, "CLEAN_DIR", root / "clean"),
              patch.object(pd.DataFrame, "to_csv", side_effect=fail_after_commit) as csv,
              redirect_stdout(stdout), redirect_stderr(stderr)):
            report = DataPort(db).run_intake("wgc_etf", str(raw))
        csv.assert_called_once()
        assert report.success and report.written == 2 and report.parsed == 2
        assert "clean CSV" in report.message
        assert "2 行" in stdout.getvalue()
        assert "fixture CSV rejected" in stderr.getvalue()
        assert not (root / "clean" / f"{TABLE}.csv").exists()


def test_invalid_source_requests_do_not_fetch():
    from unittest.mock import Mock

    with TemporaryDirectory() as directory:
        root = Path(directory)
        raw, db = _fixture(root)
        registry = registration.load_registry(targets={TARGET: db, "other": root / "other.sqlite"})
        fetch = Mock()
        sources = dict(registry.sources)
        assert not any(source.dataset == DATASET for source in sources.values())
        sources["wgc_etf"] = registration.Source("wgc_etf", DATASET, "api", "raw", fetch,
                                                    parser_id="wgc_etf_xlsx", schedule=registration.Schedule("series"))
        registry = replace(registry, sources=sources)
        before = db.read_bytes()
        for target, mode in (("missing", "commit"), ("other", "commit"), (TARGET, "invalid")):
            try:
                run_source("wgc_etf", target, params={"path": raw}, mode=mode, registry=registry)
            except IntakeError as exc:
                assert exc.stage == "validate"
            else:
                raise AssertionError(f"accepted invalid request: {target}/{mode}")
        result = submit(DATASET, TARGET, kind="raw", format="xlsx", content=raw,
                        provenance={"origin": "manual"}, registry=registry)
        assert len(result.changes[TABLE]) == 2
        fetch.assert_not_called()
        assert db.read_bytes() == before and not (root / "other.sqlite").exists()
