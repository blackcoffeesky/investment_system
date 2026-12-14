from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from text_analysis.analysis.index import listing, refresh
from text_analysis.document_store import DocumentStore


T1 = datetime(2026, 12, 14, 9, tzinfo=timezone.utc)
T2 = T1.replace(hour=10)
T3 = T1.replace(hour=11)
SHA = "a" * 64
NEW = "b" * 64


class Port:
    def __init__(self, *rows):
        self.rows = rows

    def list_report_originals(self):
        return self.rows

    def read_report_file(self, *args):
        raise AssertionError("index must not read PDF")


class NoPages(DocumentStore):
    def query(self, *args, **kwargs):
        raise AssertionError("index must not read pages")

    def image(self, *args, **kwargs):
        raise AssertionError("index must not read PNG")


def origin(info_code="ID", **updates):
    return dict(dict(source="provider", info_code=info_code, title="报告", org="机构",
                     date="2026-12-01", url="https://example.com"), **updates)


def original(*origins, sha=SHA):
    return dict(sha256=sha, published_date="1900-01-01", origins=list(origins))


def test_index_without_pdf_and_independent_origins():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "index.sqlite"
        one, two = origin("one"), origin("two", org="另一家", date="2026-12-02T10:30:00+08:00")
        port = Port(original(one, two))
        assert refresh(db, port, documents=NoPages(db), parser_version="1", observed_at=T1) == {
            "originals": 1, "logical_reports": 2, "snapshots": 2, "appended": 2,
        }
        found = {row["info_code"]: row for row in listing(db)}
        assert found["one"]["published_date"] == "2026-12-01"
        assert found["one"]["available_at"] is None and found["one"]["parse"] is None
        assert found["two"]["org"] == "另一家"
        assert found["two"]["published_precision"] == "second"
        assert len({row["report_id"] for row in found.values()}) == 2
        duplicate = dict(reversed(list(one.items())))
        duplicate["industry"] = " null "
        assert refresh(db, Port(original(two, duplicate, one, origin("one", title=None))), observed_at=T2)["appended"] == 0


def test_index_history_as_of_and_new_pdf():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "index.sqlite"
        first = original(origin())
        correction = original(origin(title="订正"))
        refresh(db, Port(first), observed_at=T1)
        refresh(db, Port(correction), observed_at=T2)
        revision = original(origin(title="新版本"), sha=NEW)
        refresh(db, Port(correction, revision), observed_at=T3)
        assert not listing(db, as_of=T1.replace(hour=8))
        assert listing(db, as_of=T1)[0]["title"] == "报告"
        assert listing(db, as_of=T2)[0]["title"] == "订正"
        assert listing(db, sha=NEW)[0]["title"] == "新版本"
        assert listing(db)[0]["sha256"] == NEW
        assert len(listing(db, history=True)) == 3
        assert refresh(db, Port(revision, correction), observed_at=T3)["appended"] == 0


def test_index_missing_manual_and_conflicted_duplicates():
    with TemporaryDirectory() as directory:
        db = Path(directory) / "index.sqlite"
        rows = Port(original(), original(origin("multi", org="A"), origin("multi", org="B")),
                    original(dict(source="manual"), sha=NEW))
        refresh(db, rows, observed_at=T1)
        assert len(listing(db)) == 3
        keyed = {r["source"]: r for r in listing(db)}
        assert keyed["unattributed"]["title"] is None
        assert keyed["manual"]["available_at"] is None
        assert keyed["provider"]["conflicts"] == ["org"]
        assert keyed["provider"]["org"] is None
        assert len(keyed["provider"]["source_snapshot"]) == 2


def test_index_reference_manifest_fixture_when_local_archive_available():
    archive = Path("history/archive/tasks/2026-12-12-report-text-batch/manifest.json")
    if not archive.is_file():
        return  # Local archive isn't versioned; the synthetic tests always execute.
    rows = json.loads(archive.read_text(encoding="utf-8"))
    with TemporaryDirectory() as directory:
        db = Path(directory) / "index.sqlite"
        counts = refresh(db, Port(*rows), observed_at=T1)
        assert counts == {"originals": 564, "logical_reports": 564, "snapshots": 564, "appended": 564}
        assert refresh(db, Port(*reversed(rows)), observed_at=T2)["appended"] == 0
        indexed = listing(db)
        assert sum(all(r[k] for k in ("title", "org", "published_date", "url")) for r in indexed) == 564
        assert all(r["parse"] is None and r["available_at"] is None for r in indexed)
