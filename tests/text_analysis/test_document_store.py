"""Structured page snapshots use isolated temporary SQLite files."""

from contextlib import closing
from copy import deepcopy
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from text_analysis.document_store import DocumentStore


def fixture() -> dict:
    document: dict = dict(sha256="a" * 64, parser_id="layout", parser_version="1")
    page = dict(
        width=400,
        height=600,
        rotation=0,
        status="text",
        native_text="原生",
        blocks=[
            dict(type="heading", order=1, text="阅读"),
            dict(type="table", order=2, status="review", cells=[{"text": "-1%"}]),
        ],
        ocr=[{"alternatives": ["1%"]}],
        timings={"elapsed": 5},
    )
    document["pages"] = [dict(deepcopy(page), page_number=i) for i in (1, 2, 3)]
    return document


def query(store, *, diagnostic=False, page=None, version="1"):
    return store.query(
        "a" * 64,
        parser_id="layout",
        parser_version=version,
        page=page,
        diagnostic=diagnostic,
    )


def test_exact_snapshot_and_partial_promotion():
    with TemporaryDirectory() as tmp:
        store = DocumentStore(Path(tmp) / "test.sqlite")
        full = fixture()
        partial = deepcopy(full)
        partial["pages"][1].update(status="partial", errors=["injected"])
        assert store.save(partial, {"engine": "frozen"})
        assert query(store) is None
        diagnostic = query(store, diagnostic=True)
        assert diagnostic and diagnostic["errors"] == {"2": ["injected"]}
        assert store.save(full, {"engine": "frozen"})
        assert not store.save(full, {"engine": "frozen"})
        assert query(store, version="missing") is None
        result = query(store, page=2)
        assert result and result["page_count"] == 3 and result["state"] == "complete"
        (page,) = result["pages"]
        assert (
            page["page_number"] == 2
            and page["native_text"] == "原生"
            and page["reading_text"] == "阅读"
        )
        assert page["blocks"] == full["pages"][1]["blocks"] and "timings" not in page
        full["sha256"] = "b" * 64
        try:
            store.save(full, {"engine": "changed"})
        except ValueError as exc:
            assert "configuration" in str(exc)
        else:
            raise AssertionError("version reused with a different configuration")


def test_rollback_page_and_final_commit_failure():
    class RejectCommit(sqlite3.Connection):
        def commit(self):
            raise sqlite3.OperationalError("injected commit")

    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "test.sqlite"
        store = DocumentStore(path)
        assert store.save(fixture(), {"engine": "frozen"})
        for number in (2, 3, None):
            new = dict(fixture(), parser_version="2")
            if number:
                with closing(sqlite3.connect(path)) as con, con:
                    con.execute(f"""CREATE TRIGGER reject BEFORE INSERT ON document_page
                        WHEN NEW.page_number={number} BEGIN SELECT RAISE(ABORT,'injected page'); END""")
            else:

                class BrokenStore(DocumentStore):
                    def _connect(self):
                        return sqlite3.connect(self.db, factory=RejectCommit)

                store = BrokenStore(path)
            try:
                store.save(new, {"engine": "frozen"})
            except sqlite3.Error as exc:
                assert str(exc) == ("injected page" if number else "injected commit")
            else:
                raise AssertionError("fault not reached")
            with closing(sqlite3.connect(path)) as con, con:
                assert con.execute(
                    "SELECT DISTINCT parser_version FROM document_page"
                ).fetchall() == [("1",)]
                assert con.execute(
                    "SELECT DISTINCT parser_version FROM document_parse"
                ).fetchall() == [("1",)]
                con.execute("DROP TRIGGER IF EXISTS reject")
