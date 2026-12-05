from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import pandas as pd

from datahub import registration, sync as update


def test_static_and_eav_keep_source_range_and_rollback_failed_commit():
    cases = (
        ("company", pd.DataFrame({"code": ["sh600000"], "name": ["before"], "list_date": ["2024-07-01"]}),
         "name", "after", "SELECT name,list_date FROM company", ("before", "2024-07-01")),
        ("finances", pd.DataFrame({"thscode": ["600000.SH"], "report": ["2024-4"], "abilities": ["profit"],
                                   "index_id": ["sum"], "value": ["1.25000"]}),
         "value", "after", "SELECT value,report FROM finances", ("1.25000", "2024-4")),
    )
    for table, valid, column, new, query, expected in cases:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            db = root / "fixture.sqlite"
            registry = registration.load_registry(targets={"business": db})
            fetch = Mock(__name__=table, return_value=valid)
            registry = replace(registry, sources={**registry.sources, table: replace(registry.sources[table], fetch=fetch)})

            def daily():
                return update.run(end="2024-06-30", today="2024-06-30", only=[table], force=True,
                                  registry=registry).iloc[0]

            class RejectCommit(sqlite3.Connection):
                rejected = False

                def commit(self):
                    if (self.in_transaction and not self.rejected
                            and self.execute(f'SELECT 1 FROM "{table}" WHERE "{column}"=?', (new,)).fetchone()):
                        self.rejected = True
                        raise sqlite3.OperationalError("fixture non-date commit rejected")
                    super().commit()

            with patch.object(update, "MISSING_DIR", root / "logs"):
                assert daily()["committed"] == {table: 1}
                fetch.return_value = pd.concat([valid, valid])
                rejected = daily()
                assert rejected["stage"] == "validate" and rejected["committed"] == {}
                fetch.return_value = valid.assign(**{column: new})
                before_sync_query = "SELECT last_at FROM sync_log WHERE name=?"
                with closing(sqlite3.connect(db)) as con:
                    assert con.execute(query).fetchall() == [expected]
                    before_sync = con.execute(before_sync_query, (table,)).fetchone()
                connections = []

                def connect(path):
                    con = sqlite3.connect(path, factory=RejectCommit)
                    connections.append(con)
                    return con

                with patch.object(update, "connect", side_effect=connect):
                    failed = daily()
                assert connections[0].rejected and failed["rows"] == 0 and failed["committed"] == {}
                assert failed["stage"] == "data" and "fixture non-date commit rejected" in failed["msg"]
                with closing(sqlite3.connect(db)) as con:
                    assert con.execute(query).fetchall() == [expected]
                    assert con.execute(before_sync_query, (table,)).fetchone() == before_sync
