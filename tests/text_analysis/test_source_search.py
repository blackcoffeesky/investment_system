"""Read-only source classification search contract."""
from contextlib import closing
from datetime import date, datetime, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

from ontology import load_ontology
from text_analysis.analysis import index, search


def test_source_search_scope_versions_history_and_conflicts():
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "index.sqlite"
        with closing(sqlite3.connect(db)) as con:
            con.execute(index._TABLE)
            cases = [
                ("revised", 1, ["hbm", "memory_chip"], False),
                ("revised", 2, [], True),
                ("legacy", 1, None, False),
                ("direct", 1, ["semiconductors", "hbm"], False),
            ]
            for rid, day, concepts, conflict in cases:
                ts = f"2026-12-0{day}T00:00:00.000000Z"
                row = dict(report_id=rid, report_type="industry", published_date="2026-12-01",
                           org="Org", conflicts=["source_concept_ids"] if conflict else [])
                if concepts is not None:
                    row.update(source_concept_ids=concepts, source_ontology_version="assigned-version")
                con.execute("""INSERT INTO report_index
                    (report_id, sha256, source, metadata_sha256, snapshot_sha256, observed_at, record)
                    VALUES (?,?,?,?,?,?,?)""", (rid, rid, "fixture", "m", "s", ts, json.dumps(row)))
            con.commit()

        before = db.read_bytes()
        assert [r["report_id"] for r in search.listing(db, unassigned=True)] == ["legacy"]
        assert [r["report_id"] for r in search.listing(db, concept_conflict=True)] == ["revised"]
        broad = search.listing(db, concept_id="semiconductors", include_descendants=True)
        assert [r["report_id"] for r in broad] == ["direct"]
        assert broad[0]["concept_match"] == {
            "concept_id": "semiconductors", "reason": "direct",
            "matched_direct_ids": ["hbm", "semiconductors"],
            "assigned_ontology_version": "assigned-version",
            "expansion_ontology_version": load_ontology().version,
        }
        strict = search.listing(db, concept_id="semiconductors")
        assert strict[0]["concept_match"]["matched_direct_ids"] == ["semiconductors"]
        assert strict[0]["concept_match"]["expansion_ontology_version"] is None
        old = search.listing(db, report_id="revised", concept_id="semiconductors", include_descendants=True,
                             as_of=datetime(2026, 12, 1, tzinfo=timezone.utc), org="Org",
                             report_type="industry", published_to=date(2026, 12, 1))
        assert len(old) == 1 and old[0]["concept_match"]["reason"] == "descendant"
        assert old[0]["concept_match"]["matched_direct_ids"] == ["hbm", "memory_chip"]
        assert len(search.listing(db, concept_id="semiconductors", include_descendants=True, history=True)) == 2
        assert search.listing(db, published_from=date(2026, 12, 2)) == []
        assert search.listing(db, org="Unknown") == []
        assert db.read_bytes() == before


def test_index_list_search_cli_does_not_import_analysis_or_document_runtime():
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "absent.sqlite"
        code = """
import importlib.abc
import sys
class Gate(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {'text_analysis.document_store', 'text_analysis.analysis.model',
                        'text_analysis.analysis.reading', 'text_analysis.analysis.pipeline',
                        'text_analysis.analysis.site'}:
            raise RuntimeError(fullname)
sys.meta_path.insert(0, Gate())
from text_analysis.analysis.__main__ import main
sys.argv = ['fixture', '--db', sys.argv[1], 'index-list',
            '--concept', 'semiconductors', '--include-descendants']
raise SystemExit(main())
"""
        result = subprocess.run([sys.executable, "-B", "-c", code, str(db)],
                                check=True, capture_output=True, text=True)
        assert result.stdout.strip() == "[]"
        assert not db.exists()

        original = Path(tmp) / "original.sqlite"
        with closing(sqlite3.connect(original)) as con:
            con.execute("CREATE TABLE placeholder (id INTEGER)")
        build_code = code.replace(
            "'index-list',\n            '--concept', 'semiconductors', '--include-descendants'",
            "'index-build', '--original-db', sys.argv[2]",
        )
        result = subprocess.run([sys.executable, "-B", "-c", build_code, str(db), str(original)],
                                check=True, capture_output=True, text=True)
        assert json.loads(result.stdout) == {"originals": 0, "logical_reports": 0,
                                             "snapshots": 0, "appended": 0}
        assert db.exists()
