"""Core reads use the DataPort database, through the public port."""

from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from datahub.core.schema import DATA_DDL
from datahub.port import DataPort


def test_storage_ports_read_their_bound_database():
    with TemporaryDirectory() as directory:
        ports = []
        for index, value in enumerate((11, 29)):
            path = Path(directory) / f"db-{index}.sqlite"
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript(DATA_DDL)
                db.execute("CREATE TABLE sample(date TEXT PRIMARY KEY, value REAL)")
                db.execute("INSERT INTO sample VALUES ('2024-06-03', ?)", (value,))
                db.execute("INSERT INTO metadata(name, n_rows) VALUES ('sample',1)")
            port = DataPort(path)
            ports.append(port)
            assert port.tables() == ["sample"]
            assert "sample" in port.metadata()["name"].tolist()
            assert port.read("sample").iloc[0] == value
            assert port.read_many(["sample"]).iloc[0, 0] == value
            assert port.series_map(["sample"])["sample"].iloc[0] == value
