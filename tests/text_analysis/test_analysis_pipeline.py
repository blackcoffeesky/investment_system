from contextlib import closing
from copy import deepcopy
from hashlib import file_digest
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from text_analysis.analysis import store
from text_analysis.analysis.pipeline import Task, run_legacy, run_task
from text_analysis.analysis.reading import WEIGHTS


SHA = "a" * 64


class Counts:
    def __init__(self):
        self.heads = self.pages = self.pngs = self.clients = self.requests = 0
        self.payload = "b" * 64
        self.fail = False

    def head(self, digest, *, parser_id, parser_version):
        self.heads += 1
        return dict(sha256=digest, parser_id=parser_id, parser_version=parser_version,
                    payload_sha256=self.payload, state="complete")

    def query(self, digest, *, parser_id, parser_version):
        self.pages += 1
        return dict(
            sha256=digest, parser_id=parser_id, parser_version=parser_version,
            payload_sha256=self.payload, state="complete",
            pages=[dict(page_number=1, blocks=[
                dict(type="heading", order=1, text="电力设备需求改善"),
                dict(type="figure", order=2, purpose="figure", status="ok", evidence_id="fig",
                     image_sha256="c" * 64, labels={"title": [1]}),
            ])],
        )

    def image(self, key, *, content=False):
        assert content
        self.pngs += 1
        return dict(sha256=SHA, parser_id="text_analysis.layout", parser_version="1",
                    page_number=1, block_order=2, image_sha256="c" * 64, content=b"fixture")

    def client(self, log):
        self.clients += 1
        def respond(*args):
            self.requests += 1
            if self.fail:
                raise ValueError("fixture failure")
            return dict(
                category="行业研究", subcategory=None, conclusion="需求改善", summary="需求改善",
                summary_evidence=["T001"], industries=[], topics=[], companies=[], keywords=[],
                claims=[dict(text="需求改善", explanation="", qualification="", kind="事实",
                             evidence=["T001"])],
                risks=[], figures=[], numbers=[],
                quality={k: dict(score=None, reason="未评", evidence=[]) for k in WEIGHTS},
            )
        return respond


def sample(**updates):
    return dict(sha256=SHA, report_id="source-one", index_id=1,
                metadata={"title": "报告", "org": "机构", "date": "2026-12-02", **updates})


def test_legacy_hit_reads_zero_pages_pngs_clients_requests(monkeypatch=None):
    with TemporaryDirectory() as directory:
        db = Path(directory) / "t.sqlite"
        counts = Counts()
        first = run_legacy(db, counts, sample(), client=counts.client, labels={"phase": "first"})
        assert first["status"] == "complete"
        assert (counts.pages, counts.pngs, counts.clients, counts.requests) == (1, 1, 1, 1)
        credentials = os.environ.pop("DeepSeek_API_KEY", None)
        try:
            second = run_legacy(db, counts, sample(url="https://changed.example"),
                                client=counts.client, labels={"phase": "other"})
        finally:
            if credentials is not None:
                os.environ["DeepSeek_API_KEY"] = credentials
        assert second["reused"] and second["run_id"] == first["run_id"]
        assert counts.heads == 2
        assert (counts.pages, counts.pngs, counts.clients, counts.requests) == (1, 1, 1, 1)
        assert len(store.listing(db)) == 1


def test_consumed_revision_identity_and_force_preserve_complete():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "t.sqlite"
        docs = Counts()
        first = run_legacy(db, docs, sample(), client=docs.client)
        revised = run_legacy(db, docs, sample(title="更正"), client=docs.client)
        assert revised["run_id"] != first["run_id"]
        docs.payload = "d" * 64
        parsed = run_legacy(db, docs, sample(title="更正"), client=docs.client, version="2")
        assert parsed["input_sha256"] != revised["input_sha256"]
        docs.fail = True
        failed = run_legacy(db, docs, sample(title="更正"), client=docs.client, force=True, version="2")
        assert failed["status"] == "failed" and len(store.listing(db)) == 4
        hit = run_legacy(db, docs, sample(title="更正"), client=docs.client, version="2")
        assert hit["run_id"] == parsed["run_id"]


def test_source_only_and_reviews_do_not_reuse_or_trigger_other_tasks():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "t.sqlite"
        task = Task("rating-fixture", "1", "fixture/1", ("org",), False)
        other = Task("brief-fixture", "1", "fixture/1", ("org",), False)
        executed = []
        def reading(record, identity, source):
            assert identity is None and source == {"org": "机构"}
            executed.append(record["task"])
            return "complete"
        def review(record, identity, source):
            return "unconfirmed"
        r = run_task(db, None, sample(), task, {}, reading)
        assert run_task(db, None, sample(title="unrelated"), task, {}, reading)["run_id"] == r["run_id"]
        one = run_task(db, None, sample(), other, {}, review)
        two = run_task(db, None, sample(), other, {}, review)
        assert executed == ["rating-fixture"] and one["run_id"] != two["run_id"]


def test_write_failure_does_not_modify_history_and_can_retry():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "t.sqlite"
        docs = Counts()
        first = run_legacy(db, docs, sample(), client=docs.client)
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("""CREATE TRIGGER reject_analysis BEFORE INSERT ON report_analysis
                           BEGIN SELECT RAISE(ABORT,'fixture write failed'); END""")
        try:
            run_legacy(db, docs, sample(), client=docs.client, force=True)
        except sqlite3.IntegrityError as exc:
            assert "fixture write failed" in str(exc)
        else:
            raise AssertionError("failed write was swallowed")
        assert store.listing(db) == [first]
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("DROP TRIGGER reject_analysis")
        second = run_legacy(db, docs, sample(), client=docs.client, force=True)
        assert second["run_id"] != first["run_id"] and len(store.listing(db)) == 2


def test_legacy_migration_bytewise_archive_copy():
    source = Path("history/archive/tasks/2026-12-14-phase8/eval.sqlite").resolve()
    if not source.is_file():
        return
    with TemporaryDirectory() as directory:
        db = Path(directory) / "copy.sqlite"
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(db)) as dst:
                src.backup(dst)
        before = store.listing(db)
        assert store.migrate(db) == len(before) == 92
        assert before == store.listing(db) and store.migrate(db) == 0
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(db)) as dst:
                old = src.execute("SELECT * FROM report_analysis ORDER BY run_id").fetchall()
                new = dst.execute("SELECT "+",".join(store._OLD)+" FROM report_analysis ORDER BY run_id").fetchall()
                assert old == new
                assert dst.execute("PRAGMA integrity_check").fetchone() == ("ok",)
