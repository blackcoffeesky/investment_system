"""WGC quarterly intake and relocated CSV runtime sources."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from shutil import copyfile
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pandas as pd
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import Workbook

from datahub import registration, update
from datahub.core.schema import DATA_DDL
from datahub import intake as cli
from datahub.intake import run_source
from datahub.parsers import wgc_holdings
from datahub.port import DataPort
from datahub.sources import csv_files
from datahub.web import routes

ROOT = Path(__file__).resolve().parents[2]


def _fixture(root):
    path = root / "holdings.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "Data"
    sheet.append(["Country", "Q1 26", "Q2 26"])
    for index, country in enumerate(wgc_holdings._basket()):
        sheet.append([country, 1, "AWAITED" if index == 0 else 2])
    book.save(path)
    book.close()
    db = root / "seed.sqlite"
    with closing(sqlite3.connect(db)) as con, con:
        con.executescript(DATA_DDL)
        con.execute("CREATE TABLE cb_holdings(date TEXT PRIMARY KEY,value REAL)")
        con.execute("INSERT INTO cb_holdings VALUES ('2026-03-31', 1)")
        con.execute("INSERT INTO sync_log VALUES ('cb_holdings','sentinel')")
    return path, db


def _snapshot(path):
    with closing(sqlite3.connect(path)) as con:
        return tuple(con.execute(query).fetchall() for query in (
            "SELECT * FROM cb_holdings ORDER BY date",
            "SELECT * FROM metadata ORDER BY name",
            "SELECT * FROM sync_log ORDER BY name",
        ))


def test_wgc_holdings_web_cli_port_and_source_share_the_import():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        raw, seed = _fixture(root)
        app = FastAPI()
        app.include_router(routes.router)
        web_db = root / "web.sqlite"
        copyfile(seed, web_db)
        original = registration.load_registry
        before = web_db.read_bytes()
        with (patch.object(registration, "load_registry", side_effect=lambda: original(
                  targets={"business": web_db})),
              patch.object(routes, "RAW_DIR", root / "uploads"),
              patch.object(cli, "CLEAN_DIR", root / "web-exports"),
              TestClient(app, follow_redirects=False) as client):
            for load in ("0", "1"):
                response = client.post("/data/upload", data={"source": "wgc", "load": load},
                                       files={"file": (raw.name, raw.read_bytes())})
                assert response.status_code == 303, response.text
                if load == "0":
                    assert web_db.read_bytes() == before
            invalid = client.post("/data/upload", data={"source": "wgc", "kind": "standard"},
                                  files={"file": ("holdings.csv", b"date,value\n")})
            assert invalid.status_code == 400

        paths = [root / f"{name}.sqlite" for name in ("cli", "compat", "port", "source")]
        for path in paths:
            copyfile(seed, path)
        for entry, db in zip(("datahub.intake", "datahub.fin.intake"), paths):
            (root / "sitecustomize.py").write_text(
                "from pathlib import Path\n"
                "from datahub import registration\n"
                "from datahub import intake as cli\n"
                "_load = registration.load_registry\n"
                f"registration.load_registry = lambda: _load(targets={{'business': Path({str(db)!r})}})\n"
                f"cli.CLEAN_DIR = Path({str(root / 'cli-exports')!r})\n",
                encoding="utf8",
            )
            env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(root), str(ROOT))),
                       DATAHUB_TEST="1", PYTHONIOENCODING="utf8", PYTHONDONTWRITEBYTECODE="1")
            for mode in ("--dry-run", "--load"):
                result = subprocess.run([sys.executable, "-m", entry, "wgc", str(raw), mode],
                                        env=env, capture_output=True, encoding="utf8", timeout=30)
                assert result.returncode == 0, (result.stdout, result.stderr)
                if mode == "--dry-run":
                    assert db.read_bytes() == before
                else:
                    assert "2 行" in result.stdout

        with patch.object(cli, "CLEAN_DIR", root / "port-exports"):
            report = DataPort(paths[2]).run_intake("wgc", str(raw))
            assert report.success and report.written == report.parsed == 2
        report = run_source("wgc", "business", params={"path": raw}, mode="commit",
                            registry=original(targets={"business": paths[3]}))
        assert report.written == {"cb_holdings": 2}
        assert all(_snapshot(db) == _snapshot(web_db) for db in paths)
        rows, metadata, sync = _snapshot(web_db)
        size = len(wgc_holdings._basket())
        assert rows == [("2026-03-31", size), ("2026-06-30", size * 2 - 1)]
        assert any(row[0] == "cb_holdings" and row[2] == "Q" for row in metadata)
        assert sync == [("cb_holdings", "sentinel")]


def test_intake_load_rolls_back_rows_when_metadata_refresh_fails():
    with TemporaryDirectory() as directory:
        raw, db = _fixture(Path(directory))
        before = _snapshot(db)
        with closing(sqlite3.connect(db)) as con, con:
            con.executescript("""
                CREATE TRIGGER reject_wgc_refresh BEFORE UPDATE OF end_date ON metadata
                WHEN NEW.name = 'cb_holdings' AND NEW.end_date = '2026-06-30'
                BEGIN SELECT RAISE(ABORT, 'fixture metadata failure'); END;
            """)
        with patch.object(cli, "CLEAN_DIR", Path(directory) / "exports"):
            report = DataPort(db).run_intake("wgc", str(raw))
            assert not report.success and report.written == 0
            assert _snapshot(db) == before
            assert not cli.CLEAN_DIR.exists()
            with closing(sqlite3.connect(db)) as con, con:
                con.execute("DROP TRIGGER reject_wgc_refresh")
            assert DataPort(db).run_intake("wgc", str(raw)).written == 2


def test_daily_reads_both_relocated_csv_files():
    names = ("equity_fin_monthly", "insider_net")
    with TemporaryDirectory() as directory:
        db = Path(directory) / "csv.sqlite"
        registry = registration.load_registry(targets={"business": db})
        expected = {}
        for table in names:
            source = registry.sources[table]
            assert source.fetch is csv_files.manual_table
            data = pd.read_csv(csv_files.CLEAN_DIR / f"{table}.csv", comment="#")
            expected[table] = data[["date", "value"]].dropna().sort_values("date")
        report = update.run(start="2000-01-01", end="2026-12-03", only=list(names), force=True,
                            today="2026-12-03", registry=registry)
        assert report["table"].tolist() == list(names)
        assert report["status"].tolist() == ["ok", "ok"]
        with closing(sqlite3.connect(db)) as con:
            for table in names:
                actual = pd.read_sql_query(f"SELECT date,value FROM {table} ORDER BY date", con)
                frame = expected[table].loc[expected[table]["date"] <= "2026-12-03"].reset_index(drop=True)
                pd.testing.assert_frame_equal(actual, frame, check_dtype=False, atol=1e-12, rtol=0)
