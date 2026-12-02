"""Default-library protection through the shared SQLite connection helpers."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from datahub.core import conn
from datahub.core.schema import DATA_DDL
from datahub.fin.check import ack, data_health, missing_table, run


def _assert_readonly(write):
    try:
        write()
    except sqlite3.OperationalError as exc:
        assert "readonly" in str(exc).lower(), exc
    else:
        raise AssertionError("写入应被默认库防护拒绝")


def test_default_path_is_readonly_and_other_paths_are_writable():
    with TemporaryDirectory() as directory:
        default = Path(directory) / "default #.sqlite"
        other = Path(directory) / "temp.sqlite"
        with closing(sqlite3.connect(default)) as db:
            db.execute("CREATE TABLE probe (value TEXT)")
        with patch.object(conn, "DB_PATH", default), patch.dict(os.environ, {"DATAHUB_TEST": "1"}):
            for path in (None, default, default.parent / "unused" / ".." / default.name):
                with closing(conn.connect(path)) as db:
                    assert db.execute("SELECT COUNT(*) FROM probe").fetchone()[0] == 0
                    _assert_readonly(lambda: db.execute("INSERT INTO probe VALUES ('x')"))
            with conn.transaction(other) as db:
                db.execute("CREATE TABLE probe (value TEXT)")
                db.execute("INSERT INTO probe VALUES ('temp')")
            with closing(sqlite3.connect(other)) as db:
                assert db.execute("SELECT value FROM probe").fetchall() == [("temp",)]
        with patch.object(conn, "DB_PATH", default), patch.dict(os.environ, {"DATAHUB_TEST": "0"}):
            with conn.transaction() as db:
                db.execute("INSERT INTO probe VALUES ('normal')")
        with closing(sqlite3.connect(default)) as db:
            assert db.execute("SELECT value FROM probe").fetchall() == [("normal",)]


def test_check_reads_do_not_initialize_missing_and_ack_uses_the_guard():
    with TemporaryDirectory() as directory:
        default = Path(directory) / "default.sqlite"
        other = Path(directory) / "temp.sqlite"
        with closing(sqlite3.connect(default)) as db:
            db.executescript(DATA_DDL + "DROP TABLE missing;")
        before = default.read_bytes()
        with patch.object(conn, "DB_PATH", default), patch.dict(os.environ, {"DATAHUB_TEST": "1"}):
            assert list(missing_table().columns) == ["name", "date", "reason", "noted_at"]
            assert missing_table(default).empty
            assert run(default, today="2026-11-20").empty
            assert isinstance(data_health(today="2026-11-20", path=default), list)
            _assert_readonly(lambda: ack("sample", ["2026-11-20"]))
            _assert_readonly(lambda: ack("sample", ["2026-11-20"], path=default))
            assert ack("sample", ["2026-11-20"], "confirmed", other) == 1
            assert run(other, today="2026-11-20").empty
            assert missing_table(other)[["name", "date", "reason"]].values.tolist() == [
                ["sample", "2026-11-20", "confirmed"]
            ]
        assert default.read_bytes() == before
