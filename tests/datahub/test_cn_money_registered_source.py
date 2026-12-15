"""货币供应的独立导入与日更事务。"""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
from shutil import copyfile
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import pandas as pd

from datahub.core.schema import DATA_DDL
from datahub import sync as update
from datahub.intake import IntakeError, submit
from datahub.registration import load_registry
from datahub.sources.feeds.akshare import MONEY_TABLES

TABLES = MONEY_TABLES
PARAMS = {"start": "2024-05-01", "end": "2024-06-30"}
TODAY = "2024-07-31"


def _seed(path, *, covered):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(DATA_DDL)
        for index, table in enumerate(TABLES):
            day = "2024-06-01" if covered or index != 1 else "2024-05-01"
            db.execute(f'CREATE TABLE "{table}" (date TEXT PRIMARY KEY, value REAL)')
            db.execute(f'INSERT INTO "{table}" VALUES (?, 1)', (day,))
            db.execute("INSERT INTO metadata(name,freq,lag_days,end_date,start_date,n_rows) "
                       "VALUES (?, 'M', 0, ?, ?, 1)", (table, day, day))
            db.execute("INSERT INTO sync_log VALUES (?, 'before')", (table,))


def _snapshot(path):
    with closing(sqlite3.connect(path)) as db:
        return (
            [db.execute(f'SELECT * FROM "{table}" ORDER BY date').fetchall() for table in TABLES],
            db.execute("SELECT * FROM metadata ORDER BY name").fetchall(),
            db.execute("SELECT * FROM sync_log ORDER BY name").fetchall(),
        )


def _registry(path, fetch):
    registry = load_registry(targets={"business": path})
    return replace(registry, sources={
        **registry.sources, "cn_money": replace(registry.sources["cn_money"], fetch=fetch),
    })


def _daily(path, fetch, *, force=False):
    with patch.object(update, "MISSING_DIR", path.parent / path.stem):
        return update.run(**PARAMS, only=[TABLES[-1]], today=TODAY, force=force,
                          registry=_registry(path, fetch)).iloc[0]


def _input():
    return pd.DataFrame([[2.0, 3.0, 4.0, 5.0]], index=pd.to_datetime(["2024-06-01"]), columns=TABLES)


def test_cn_money_registration_due_and_independent_commit():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        covered, daily, independent, standard = (
            root / f"{kind}.sqlite" for kind in ("covered", "daily", "independent", "standard")
        )
        _seed(covered, covered=True)
        _seed(daily, covered=False)
        for path in (independent, standard):
            copyfile(daily, path)
        fetch = Mock(__name__="cn_money", return_value=_input())
        skipped = _daily(covered, fetch)
        assert skipped["status"] == "跳过" and not skipped["_called"]
        fetch.assert_not_called()
        result = _daily(daily, fetch)
        fetch.assert_called_once_with(**PARAMS, table=TABLES[0])
        assert result["status"] == "ok" and result["committed"] == dict.fromkeys(TABLES, 1)
        assert result["triggered_by"] == [TABLES[1]] and result["partial"] == []
        registry = _registry(independent, fetch)
        before = independent.read_bytes()
        preview = submit("cn_money", "business", kind="standard", content=fetch.return_value, registry=registry)
        assert independent.read_bytes() == before
        committed = submit("cn_money", "business", kind="standard", content=fetch.return_value, mode="commit", registry=registry)
        assert fetch.call_count == 1
        direct = submit("cn_money", "business", kind="standard", content=_input(),
                        mode="commit", registry=_registry(standard, fetch))
        for table in TABLES:
            pd.testing.assert_frame_equal(preview.changes[table], direct.changes[table], check_exact=True)
        assert committed.committed == direct.committed == dict.fromkeys(TABLES, 1)
        assert _snapshot(independent) == _snapshot(standard)
        assert _snapshot(independent)[0] == _snapshot(daily)[0]
        for path in (daily, independent):
            metadata = {row[0]: (row[5], row[6]) for row in _snapshot(path)[1]}
            assert all(metadata[table][0] == "2024-06-01" for table in TABLES)
        assert all(last != "before" for _, last in _snapshot(daily)[2])
        assert all(last == "before" for _, last in _snapshot(independent)[2])


def test_cn_money_missing_column_and_second_table_failure():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        daily, independent = root / "daily.sqlite", root / "independent.sqlite"
        _seed(daily, covered=False)
        with closing(sqlite3.connect(daily)) as db, db:
            db.executescript(f"""
                CREATE TRIGGER rejects_second BEFORE INSERT ON "{TABLES[1]}"
                BEGIN SELECT RAISE(ABORT, 'fixture second table rejected'); END;
            """)
        copyfile(daily, independent)
        before = _snapshot(daily)
        fetch = Mock(__name__="cn_money", return_value=_input().drop(columns=[TABLES[-1]]))
        registry = _registry(independent, fetch)
        rejected = _daily(daily, fetch, force=True)
        assert rejected["status"] == "失败" and rejected["stage"] == "validate"
        assert rejected["committed"] == {} and TABLES[-1] in rejected["msg"]
        assert _snapshot(daily)[0] == before[0] and _snapshot(daily)[2] == before[2]
        for content, stage in ((fetch.return_value, "validate"), (_input(), "write")):
            fetch.return_value = content
            try:
                submit("cn_money", "business", kind="standard", content=fetch.return_value, mode="commit", registry=registry)
            except IntakeError as exc:
                assert exc.stage == stage, exc
                if stage == "write":
                    assert "fixture second table rejected" in str(exc)
            else:
                raise AssertionError(f"expected {stage} failure")
            assert _snapshot(independent) == before

        result = _daily(daily, fetch, force=True)
        assert result["status"] == "失败" and result["committed"] == {TABLES[0]: 1}
        assert result["rows"] == 1 and result["partial"] == [TABLES[1]]
        assert result["stage"] == "data" and "fixture second table rejected" in result["msg"]
        actual, _, sync = _snapshot(daily)
        assert actual[0] == [("2024-06-01", 2.0)] and actual[1:] == before[0][1:]
        assert sync == before[2]


def test_cn_money_initializes_monthly_metadata_and_rechecks_later_tables():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "blank.sqlite"
        fetch = Mock(__name__="cn_money", return_value=_input())
        registry = _registry(db, fetch)

        def run():
            return update.run(**PARAMS, only=[TABLES[-1]], today=TODAY,
                              registry=registry).iloc[0]

        first = run()
        assert first["triggered_by"] == list(TABLES) and first["rows"] == 4
        with closing(sqlite3.connect(db)) as con, con:
            assert con.execute("SELECT name,freq,market,lag_days FROM metadata WHERE name LIKE 'm1_%' "
                               "OR name LIKE 'm2_%' ORDER BY name").fetchall() == [
                (table, "M", "NONE", 12) for table in sorted(TABLES)
            ]
            con.execute("UPDATE metadata SET end_date='2024-06-30' WHERE name=?", (TABLES[0],))
        skipped = run()
        assert skipped["status"] == "跳过" and not skipped["_called"]
        fetch.assert_called_once_with(**PARAMS, table=TABLES[0])

        with closing(sqlite3.connect(db)) as con, con:
            con.execute("UPDATE metadata SET end_date='2024-05-31' WHERE name=?", (TABLES[-1],))
        later = run()
        assert later["triggered_by"] == [TABLES[-1]] and later["partial"] == []
        assert fetch.call_count == 2


def test_cn_money_validates_entire_response_before_any_write():
    from datahub import pipeline

    with TemporaryDirectory() as directory:
        root = Path(directory)
        db = root / "money.sqlite"
        _seed(db, covered=False)
        before = _snapshot(db)
        valid = _input()
        fetch = Mock(__name__="cn_money")
        registry = _registry(db, fetch)
        dataset = registry.datasets["cn_money"]
        writer = Mock(wraps=dataset.write_table)
        registry = replace(registry, datasets={**registry.datasets,
                                             dataset.id: replace(dataset, write_table=writer)})
        invalid = (
            valid.assign(extra=1),
            pd.concat([valid, valid]),
            valid.set_axis(pd.to_datetime(["2024-06-30"])),
            valid.assign(**{TABLES[-1]: float("inf")}),
        )
        with (patch.object(update, "MISSING_DIR", root / "logs"),
              patch.object(pipeline, "execute", wraps=pipeline.execute) as execute):
            for content in invalid:
                fetch.return_value = content
                daily = update.run(**PARAMS, only=[TABLES[-1]], today=TODAY,
                                   force=True, registry=registry).iloc[0]
                assert daily["stage"] == "validate" and daily["rows"] == 0 and daily["committed"] == {}
                try:
                    submit("cn_money", "business", kind="standard", content=fetch.return_value, mode="commit", registry=registry)
                except IntakeError as exc:
                    assert exc.stage == "validate"
                else:
                    raise AssertionError("invalid money accepted")
                assert _snapshot(db)[::2] == before[::2]
            writer.assert_not_called()
            assert [call.kwargs["mode"] for call in execute.call_args_list] == ["daily", "commit"] * 4
