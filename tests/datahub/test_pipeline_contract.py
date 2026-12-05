from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import pandas as pd

from datahub import pipeline, sync as update
from datahub.registration import load_registry


def test_pipeline_rejects_unknown_mode_and_pending_transaction_before_parsing():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "probe.sqlite"
        dataset = load_registry().datasets["vix"]
        request = pipeline.Input("standard", object())
        with closing(sqlite3.connect(path)) as con:
            con.execute("CREATE TABLE probe (id INTEGER)")
            before = path.read_bytes()
            con.execute("INSERT INTO probe VALUES (1)")
            with patch.object(pipeline, "_parse") as parse, patch.object(pipeline, "connect") as connect:
                for target, mode, message in (
                    (path, "unknown", "未知处理模式"),
                    (con, "daily", "空闲"),
                ):
                    try:
                        pipeline.execute(dataset, target, request, mode=mode, end="2024-06-30")
                    except pipeline.IntakeError as exc:
                        assert exc.stage == "validate" and message in str(exc)
                    else:
                        raise AssertionError("invalid request executed")
                parse.assert_not_called()
                connect.assert_not_called()
            assert con.in_transaction and con.execute("SELECT * FROM probe").fetchall() == [(1,)]
            with closing(sqlite3.connect(path)) as observer:
                assert observer.execute("SELECT * FROM probe").fetchall() == []
            con.rollback()
            assert path.read_bytes() == before


def test_scheduled_dataset_without_differences_is_not_open_for_intake():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "daily.sqlite"
        base = load_registry(targets={"business": db})
        dataset = replace(base.datasets["vix"], intake=None, differences=None, finish_intake=None)
        fetch = Mock(__name__="fred", return_value=pd.Series([17.0], index=pd.to_datetime(["2024-06-03"])))
        source = replace(base.sources["vix"], fetch=fetch)
        registry = load_registry(targets={"business": db}, datasets=(dataset,), sources=(source,),
                                 plans=(base.plans["vix"],))
        assert registry.intake_datasets() == {}
        result = update.run(end="2024-06-03", today="2024-06-03", registry=registry).iloc[0]
        fetch.assert_called_once()
        assert result["status"] == "ok" and result["committed"] == {"vix": 1}
        with closing(sqlite3.connect(db)) as con:
            assert con.execute("SELECT * FROM vix").fetchall() == [("2024-06-03", 17.0)]
        before = db.read_bytes()
        for mode in ("preview", "commit"):
            try:
                pipeline.execute(dataset, db, pipeline.Input("standard", fetch.return_value), mode=mode)
            except pipeline.IntakeError as exc:
                assert exc.stage == "validate" and "差异" in str(exc)
            else:
                raise AssertionError("independent processing accepted without differences")
        assert db.read_bytes() == before


def test_intake_commit_failure_rolls_back_rows_and_metadata_on_borrowed_connection():
    from datahub.sources.api.akshare import MONEY_TABLES

    class RejectCommit(sqlite3.Connection):
        reject = False
        rejected = False

        def commit(self):
            if self.reject:
                assert self.in_transaction
                assert self.execute("SELECT MAX(date) FROM m1_yoy").fetchone() == ("2024-07-01",)
                assert self.execute("SELECT end_date FROM metadata WHERE name='m1_yoy'").fetchone() == (
                    "2024-07-01",)
                self.rejected = True
                raise sqlite3.OperationalError("fixture intake commit rejected")
            super().commit()

    with TemporaryDirectory() as directory:
        db = Path(directory) / "intake.sqlite"
        dataset = load_registry(targets={"business": db}).datasets["cn_money"]

        def snapshot():
            with closing(sqlite3.connect(db)) as con:
                return [con.execute(f'SELECT * FROM "{table}" ORDER BY 1').fetchall()
                        for table in (*MONEY_TABLES, "metadata", "sync_log")]

        def submit(con, date):
            data = pd.DataFrame([[1., 2., 3., 4.]], columns=MONEY_TABLES, index=[date])
            return pipeline.execute(dataset, con, pipeline.Input("standard", data), mode="commit")

        with closing(sqlite3.connect(db, factory=RejectCommit)) as con:
            assert submit(con, "2024-06-01").committed == dict.fromkeys(MONEY_TABLES, 1)
            before = snapshot()
            repeat = submit(con, "2024-06-01")
            assert repeat.committed == {} and all(rows.empty for rows in repeat.changes.values())
            assert not con.in_transaction and snapshot() == before
            con.reject = True
            try:
                submit(con, "2024-07-01")
            except pipeline.IntakeError as exc:
                assert exc.stage == "write" and exc.committed == {}
                assert str(exc.__cause__) == "fixture intake commit rejected"
            else:
                raise AssertionError("expected an injected commit failure")
            assert con.rejected and not con.in_transaction
            assert con.execute("SELECT MAX(date) FROM m1_yoy").fetchone() == ("2024-06-01",)
            assert snapshot() == before
