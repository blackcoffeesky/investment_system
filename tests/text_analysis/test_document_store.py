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


def illustrated(doc=None):
    from hashlib import sha256
    from text_analysis.images import _key

    document = deepcopy(doc) if doc is not None else fixture()
    # Storage verifies checksum and format marker. Rendering is exercised on real PDFs.
    data = b"\x89PNG\r\n\x1a\nillustration"
    digest = sha256(data).hexdigest()
    document["images"] = []
    for page in document["pages"][:2]:
        n = page["page_number"]
        box = [0, 0, 10, 10]
        identity = tuple(document[k] for k in ("sha256", "parser_id", "parser_version"))
        record = dict(
            sha256=identity[0],
            parser_id=identity[1],
            parser_version=identity[2],
            page_number=n,
            order=3,
            pixel_size=[10, 10],
            crop_bbox=box,
            extraction_version="test",
            purpose="figure",
            image_sha256=digest,
            evidence_id=_key(identity, n, box, "test"),
        )
        page["blocks"].append(dict(record, type="figure", status="ok", text=""))
        document["images"].append(record)
    return document, {digest: data}


def test_image_faults_and_partial_replacement():
    class RejectCommit(sqlite3.Connection):
        def commit(self):
            raise sqlite3.OperationalError("commit rejected")

    class BrokenStore(DocumentStore):
        def _connect(self):
            return sqlite3.connect(self.db, factory=RejectCommit)

    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "test.sqlite"
        store = DocumentStore(path)
        assert store.save(dict(fixture(), parser_version="old"), {"engine": "fixture"})
        doc, content = illustrated()
        for table, predicate in (
            ("image_content", "1=1"),
            ("document_image", "NEW.page_number=1"),
            ("document_image", "NEW.page_number=2"),
            (None, ""),
        ):
            if table:
                with closing(sqlite3.connect(path)) as con, con:
                    con.execute(
                        f"CREATE TRIGGER reject BEFORE INSERT ON {table} WHEN {predicate} BEGIN SELECT RAISE(ABORT,'image rejected'); END"
                    )
            writer = store if table else BrokenStore(path)
            try:
                writer.save(doc, {"engine": "fixture"}, images=content)
            except sqlite3.Error as exc:
                assert str(exc) == ("image rejected" if table else "commit rejected")
            else:
                raise AssertionError("fault not reached")
            with closing(sqlite3.connect(path)) as con, con:
                assert con.execute(
                    "SELECT parser_version FROM document_parse"
                ).fetchall() == [("old",)]
                assert con.execute("SELECT count(*) FROM image_content").fetchone() == (
                    0,
                )
                assert con.execute(
                    "SELECT count(*) FROM document_image"
                ).fetchone() == (0,)
                con.execute("DROP TRIGGER IF EXISTS reject")

        partial = deepcopy(doc)
        partial["pages"][2].update(status="partial", errors=["unreadable"])
        assert store.save(partial, {"engine": "fixture"}, images=content)
        evidence = doc["images"][0]["evidence_id"]
        assert store.image(evidence) is None
        assert store.image(evidence, diagnostic_identity=("a" * 64, "layout", "1"))
        try:
            BrokenStore(path).save(doc, {"engine": "fixture"}, images=content)
        except sqlite3.Error as exc:
            assert str(exc) == "commit rejected"
        else:
            raise AssertionError("fault not reached")
        with closing(sqlite3.connect(path)) as con:
            assert con.execute(
                "SELECT state FROM document_parse WHERE parser_version='1'"
            ).fetchone() == ("partial",)
            assert con.execute("SELECT count(*) FROM image_content").fetchone() == (1,)
            assert con.execute("SELECT count(*) FROM document_image").fetchone() == (2,)
        assert store.save(doc, {"engine": "fixture"}, images=content)
        image = store.image(evidence, content=True)
        assert image is not None and image["content"] == next(iter(content.values()))
        other, content = illustrated(dict(fixture(), sha256="d" * 64))
        try:
            BrokenStore(path).save(other, {"engine": "fixture"}, images=content)
        except sqlite3.Error as exc:
            assert str(exc) == "commit rejected"
        else:
            raise AssertionError("fault not reached")
        assert store.versions("d" * 64) == []
        assert store.image(evidence, content=True)


def test_shared_image_concurrency_and_reference_binding():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "test.sqlite"
        store = DocumentStore(path)
        a = illustrated()
        b = illustrated(dict(fixture(), sha256="b" * 64))
        for field, value in (
            ("sha256", "b" * 64),
            ("parser_version", "other"),
            ("page_number", 2),
        ):
            doc = deepcopy(a[0])
            doc["images"][0][field] = value
            try:
                store.save(doc, {"engine": "fixture"}, images=a[1])
            except ValueError as exc:
                assert "evidence" in str(exc)
            else:
                raise AssertionError("wrong reference accepted")
        for pair, expected in (
            ((a, a), [False, True]),
            ((b, illustrated(dict(fixture(), parser_version="2"))), [True, True]),
        ):
            ready = Barrier(2)

            def save(item):
                ready.wait(timeout=5)
                return DocumentStore(path).save(
                    item[0], {"engine": "fixture"}, images=item[1]
                )

            with ThreadPoolExecutor(2) as pool:
                assert sorted(pool.map(save, pair)) == expected
        with closing(sqlite3.connect(path)) as con:
            assert con.execute("SELECT count(*) FROM image_content").fetchone() == (1,)
            assert con.execute("SELECT count(*) FROM document_image").fetchone() == (6,)
            assert not con.execute("PRAGMA foreign_key_check").fetchall()
