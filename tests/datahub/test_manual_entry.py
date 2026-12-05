from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from datahub import registration
from datahub.web import routes


def test_manual_form_uses_registered_contract_and_counts_only_changes():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "manual.sqlite"
        registry = registration.load_registry(targets={"business": db})
        app = FastAPI()
        app.include_router(routes.router)
        templates = Mock()
        templates.TemplateResponse.side_effect = lambda request, name, context: context["result"]
        app.state.templates = templates
        with patch.object(registration, "load_registry", return_value=registry), TestClient(app) as client:
            def submit(table, date, value):
                return client.post("/data/manual", data={"table": table, "date": date, "value": value})

            for table, date, value in (("unregistered", "2024-06-30", "2"),
                                       ("cb_holdings", "2024-06-30", "2"),
                                       ("m1_yoy", "2024-06-01", "2"),
                                       ("insider_net", "2024-06-15", "2")):
                assert submit(table, date, value).status_code == 400
            assert not db.exists()
            for value, expected in (("2", 1), ("2", 0), ("3", 1)):
                response = submit("insider_net", "2024-06-30", value)
                assert response.status_code == 200 and response.json()["written"] == expected
        with closing(sqlite3.connect(db)) as con:
            assert con.execute("SELECT date,value FROM insider_net").fetchall() == [("2024-06-30", 3)]
            assert con.execute("SELECT end_date FROM metadata WHERE name='insider_net'").fetchone() == ("2024-06-30",)
            assert con.execute("SELECT * FROM sync_log").fetchall() == []
