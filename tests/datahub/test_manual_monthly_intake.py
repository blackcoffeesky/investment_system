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
                              mode=mode, registry=registry)

            before = path.read_bytes() if path.exists() else None
            assert len(load(-3, "preview").changes[table]) == 1
            assert (path.read_bytes() if path.exists() else None) == before
            assert load(-3).committed[table] == 1
            assert load(-3).committed == {}
            assert load(-4).committed[table] == 1
            for invalid in ("inf", "invalid", ""):
                try:
                    load(invalid)
                except IntakeError as exc:
                    assert exc.stage == "validate"
                else:
                    raise AssertionError("invalid value accepted")
            for invalid_csv in (
                f"date,value\n{day},1\n{day},2\n",
                "date,value\n2026-10-15,1\n",
            ):
                try:
                    submit(table, "business", kind="standard", format="csv",
                           content=invalid_csv.encode(), registry=registry)
                except IntakeError as exc:
                    assert exc.stage == "validate"
                else:
                    raise AssertionError("invalid date accepted")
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


def test_retired_csv_sources_remain_visible_as_manual_coverage():
    from datahub.check import data_health
    from datahub.core.schema import DATA_DDL
    from datahub.sync import run

    with TemporaryDirectory() as directory:
        path = Path(directory) / "coverage.sqlite"
        registry = load_registry(targets={"business": path})
        names = ("equity_fin_monthly", "insider_net")
        with closing(sqlite3.connect(path)) as con, con:
            con.executescript(DATA_DDL)

        def health(day):
            return {item["table"]: item for item in data_health(today=day, path=path)}

        for name in names:
            entry = health("2026-11-25")[name]
            assert entry["category"] == "manual" and entry["missing_meta"]
            assert "--kind standard" in entry["text"]
            try:
                run(only=[name], dry_run=True, registry=registry)
            except ValueError as exc:
                assert f"datahub.intake {name} <csv> --kind standard" in str(exc)
            else:
                raise AssertionError("manual source remained scheduled")

        for name, day in zip(names, ("2026-10-01", "2026-10-31")):
            submit(name, "business", kind="standard", format="csv", mode="commit",
                   content=f"date,value\n{day},1\n".encode(), registry=registry)
            entry = health("2026-11-25")[name]
            assert entry["category"] == "manual" and entry["level"] == "ok"
            assert entry["actual"] == day
            overdue = health("2026-12-25")[name]
            assert overdue["overdue"] and "--kind standard" in overdue["text"]


def test_dataset_preview_returns_differences_and_commit_counts_actual_rows():
    from datahub import intake

    with TemporaryDirectory() as directory:
        root = Path(directory)
        db = root / "preview.sqlite"
        raw = root / "sample.csv"
        raw.write_text("date,value\n2026-10-31,-3\n", encoding="utf8")
        registry = load_registry(targets={"business": db})
        report = intake.submit_file("insider_net", str(raw), kind="standard", registry=registry)
        assert report.written_rows == 0
        assert report.changes is not None and report.changes["insider_net"]["value"].tolist() == [-3.0]
        assert set(root.iterdir()) == {raw}
        report = intake.submit_file("insider_net", str(raw), load=True, kind="standard", registry=registry)
        assert report.written_rows == 1 and set(root.glob('*.csv')) == {raw}



def test_intake_options_follow_dataset_inputs_and_support_multi_table_csv():
    from datahub.port import DataPort

    with TemporaryDirectory() as directory:
        root = Path(directory)
        db = root / "business.sqlite"
        registry = load_registry(targets={"business": db})
        datasets = registry.intake_datasets()
        manual = {"cb_holdings", "gold_etf_holdings", "equity_fin_monthly", "insider_net"}
        assert set(datasets) == manual | {"vix", "cn_money", "research"}
        assert registry.intake_formats(datasets["research"], "raw") == ("pdf",)
        assert not manual.intersection(source.dataset for source in registry.sources.values())
        assert registry.intake_dataset("wgc") == datasets["cb_holdings"]
        assert registry.intake_dataset("wgc_etf") == datasets["gold_etf_holdings"]
        tables = datasets["cn_money"].tables

        raw = root / "money.csv"
        raw.write_text(f"date,{','.join(tables)}\n2026-10-01,1,2,3,4\n", encoding="utf-8")
        port = DataPort(db)
        preview = port.run_intake(source="cn_money", path=str(raw), load=False)
        assert preview.success and preview.written == 0 and not db.exists()
        assert preview.changes is not None and preview.changes["table"].tolist() == list(tables)
        assert port.run_intake(source="cn_money", path=str(raw)).written == len(tables)
        assert port.run_intake(source="cn_money", path=str(raw)).written == 0
        with closing(sqlite3.connect(db)) as con:
            assert [con.execute(f"SELECT value FROM {table}").fetchone() for table in tables] == [
                (1.0,), (2.0,), (3.0,), (4.0,)
            ]
