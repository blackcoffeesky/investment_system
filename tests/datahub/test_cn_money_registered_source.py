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
from datahub.fin import update
from datahub.intake import IntakeError, run_source, submit
from datahub.registration import load_registry
from datahub.sources.api.akshare import MONEY_TABLES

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


def _daily(path, source, *, force=False):
    with (patch.object(update, "connect", side_effect=lambda: sqlite3.connect(path)),
          patch.object(update, "SOURCES", [source]),
          patch.object(update, "MISSING_DIR", path.parent / path.stem)):
        return update.run(**PARAMS, only=[TABLES[-1]], today=TODAY, force=force).iloc[0]


def _input():
    return pd.DataFrame([[2.0, 3.0, 4.0, 5.0]], index=pd.to_datetime(["2024-06-01"]), columns=TABLES)


def test_cn_money_registration_due_and_independent_commit():
    schedule = next(s for s in update.SOURCES if s.table == "|".join(TABLES))
    source_declaration = load_registry().sources["cn_money"]
    assert schedule.func is source_declaration.fetch
    assert schedule.params == source_declaration.params
    with TemporaryDirectory() as directory:
        root = Path(directory)
        covered, legacy, daily, independent, standard = (
            root / f"{kind}.sqlite" for kind in ("covered", "legacy", "daily", "independent", "standard")
        )
        _seed(covered, covered=True)
        _seed(daily, covered=False)
        for path in (legacy, independent, standard):
            copyfile(daily, path)
        fetch = Mock(__name__="cn_money", return_value=_input())
        source = replace(schedule, func=fetch)
        skipped = _daily(covered, source)
        assert skipped["status"] == "跳过" and not skipped["_called"]
        fetch.assert_not_called()
        result = _daily(daily, source)
        fetch.assert_called_once_with(**PARAMS, table=TABLES[0])
        assert result["status"] == "ok" and result["committed"] == dict.fromkeys(TABLES, 1)
        assert result["triggered_by"] == [TABLES[1]] and result["partial"] == []
        legacy_fetch = Mock(__name__="cn_money", return_value=_input())
        legacy_source = update.Source("m1_yoy|m2_yoy|m1_level|m2_level", legacy_fetch,
                                      note="货币供应，一并取 4 张表")
        pd.testing.assert_series_equal(result, _daily(legacy, legacy_source), check_exact=True)
        legacy_fetch.assert_called_once_with(**PARAMS, table=TABLES[0])
        assert _snapshot(legacy)[:2] == _snapshot(daily)[:2]

        registry = _registry(independent, fetch)
        before = independent.read_bytes()
        preview = run_source("cn_money", "business", params=PARAMS, registry=registry)
        assert independent.read_bytes() == before
        committed = run_source("cn_money", "business", params=PARAMS, mode="commit", registry=registry)
        assert fetch.call_count == 3
        direct = submit("cn_money", "business", kind="standard", content=_input(),
                        mode="commit", provenance={"origin": "fixture"}, registry=_registry(standard, fetch))
        for table in TABLES:
            pd.testing.assert_frame_equal(preview.changes[table], direct.changes[table], check_exact=True)
        assert committed.written == direct.written == dict.fromkeys(TABLES, 1)
        assert _snapshot(independent) == _snapshot(standard)
        assert _snapshot(independent)[0] == _snapshot(daily)[0]
        for path in (daily, independent):
            metadata = {row[0]: (row[5], row[6]) for row in _snapshot(path)[1]}
            assert all(metadata[table][0] == "2024-06-01" for table in TABLES)
        assert all(last != "before" for _, last in _snapshot(daily)[2])
        assert all(last == "before" for _, last in _snapshot(independent)[2])


def test_cn_money_missing_column_and_second_table_failure():
    schedule = next(s for s in update.SOURCES if s.table == "|".join(TABLES))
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
        source, registry = replace(schedule, func=fetch), _registry(independent, fetch)
        rejected = _daily(daily, source, force=True)
        assert rejected["status"] == "失败" and TABLES[-1] in rejected["msg"]
        assert _snapshot(daily)[0] == before[0] and _snapshot(daily)[2] == before[2]
        for content, stage in ((fetch.return_value, "validate"), (_input(), "write")):
            fetch.return_value = content
            try:
                run_source("cn_money", "business", params=PARAMS, mode="commit", registry=registry)
            except IntakeError as exc:
                assert exc.stage == stage, exc
                if stage == "write":
                    assert "fixture second table rejected" in str(exc)
            else:
                raise AssertionError(f"expected {stage} failure")
            assert _snapshot(independent) == before

        result = _daily(daily, source, force=True)
        assert result["status"] == "失败" and result["committed"] == {TABLES[0]: 1}
        assert result["rows"] == 1 and result["partial"] == [TABLES[1]]
        actual, _, sync = _snapshot(daily)
        assert actual[0] == [("2024-06-01", 2.0)] and actual[1:] == before[0][1:]
        assert sync == before[2]
