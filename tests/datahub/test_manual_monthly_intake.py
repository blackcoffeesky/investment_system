from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import sqlite3

from datahub.intake import IntakeError, submit
from datahub.registration import load_registry


def test_standard_monthly_import_is_atomic_and_updates_coverage():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "intake.sqlite"
        registry = load_registry(targets={"business": path})
        for table, day in (("equity_fin_monthly", "2026-10-01"), ("insider_net", "2026-10-31")):
            def load(value, mode="commit"):
                return submit(table, "business", kind="standard", format="csv",
                              content=f"# monthly\ndate,value\n{day},{value}\n".encode(),
                              provenance={}, mode=mode, registry=registry)

            before = path.read_bytes() if path.exists() else None
            assert len(load(-3, "preview").changes[table]) == 1
            assert (path.read_bytes() if path.exists() else None) == before
            assert load(-3).written[table] == 1
            assert load(-3).written[table] == 0
            assert load(-4).written[table] == 1
            for invalid in ("inf", "invalid", ""):
                try:
                    load(invalid)
                except IntakeError as exc:
                    assert exc.stage == "validate"
                else:
                    raise AssertionError("invalid value accepted")
            with closing(sqlite3.connect(path)) as con, con:
                assert con.execute("SELECT freq, unit, lag_days, end_date FROM metadata WHERE name=?",
                                   (table,)).fetchone() == ("M", "亿元", 15, day)
                assert con.execute("SELECT COUNT(*) FROM sync_log").fetchone() == (0,)
                con.execute(f"CREATE TRIGGER fail_{table} BEFORE UPDATE OF end_date ON metadata "
                            f"WHEN new.name='{table}' BEGIN SELECT RAISE(ABORT, 'fixture'); END")
            try:
                load(-5)
            except IntakeError as exc:
                assert exc.stage == "write" and "fixture" in str(exc)
            else:
                raise AssertionError("injected write failure was ignored")
            with closing(sqlite3.connect(path)) as con, con:
                assert con.execute(f"SELECT value FROM {table}").fetchone() == (-4.0,)
                con.execute(f"DROP TRIGGER fail_{table}")
