from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import pandas as pd

from datahub import registration, sync as update


def test_registered_event_retries_failed_response_and_preserves_unreturned_columns():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        db = root / "event.sqlite"
        registry = registration.load_registry(targets={"business": db})
        table = "adj_factor"
        single = pd.DataFrame({"code": ["sz000001"], "date": ["2024-05-01"],
                               "dividend": [2.0], "bonus": [0.0]})
        source = registry.sources[table]
        fetch = Mock(__name__=table, side_effect=[
            single.assign(allot_ratio=0.25), pd.concat([single, single]),
            pd.concat([single, single.assign(date="2024-07-01")]),
        ])
        registry = replace(registry, sources={**registry.sources, table: replace(source, fetch=fetch)})

        def run(today, force=False):
            return update.run(end="2024-06-30", today=today, only=[table], force=force,
                              registry=registry).iloc[0]

        with (patch.object(update, "MISSING_DIR", root / "logs"),
              patch.object(update, "_mark_synced") as sync):
            assert run("2024-06-01", force=True)["rows"] == 1
            with closing(sqlite3.connect(db)) as con, con:
                con.execute("UPDATE metadata SET freq='SPARSE' WHERE name=?", (table,))
                con.execute("INSERT INTO sync_log VALUES (?, '2024-06-01')", (table,))
            assert not run("2024-06-02")["_called"]
            failed = run("2025-06-02")
            assert failed["stage"] == "validate" and failed["committed"] == {}
            assert sync.call_count == 1
            assert run("2025-06-02")["committed"] == {table: 2}
            assert sync.call_count == 2 and fetch.call_count == 3
        with closing(sqlite3.connect(db)) as con:
            assert con.execute("SELECT code,date,dividend,allot_ratio FROM adj_factor ORDER BY date").fetchall() == [
                ("sz000001", "2024-05-01", 2.0, 0.25), ("sz000001", "2024-07-01", 2.0, None),
            ]
