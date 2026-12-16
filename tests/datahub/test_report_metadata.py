from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

import pandas as pd

from datahub import intake, registration
from datahub.core.schema import REPORT_COLUMNS
from datahub.pipeline import Input, execute
from datahub.port import DataPort
from datahub.sources.reports.originals import (
    ORIGINAL_DATASET, ReportSource, source_fields,
)
from ontology import load_ontology


def _batch(sha, *sources, path=None):
    rows = [(sha, path or f"{sha}.pdf", 9, source.date,
             json.dumps([source_fields(source)], ensure_ascii=False)) for source in sources]
    return Input("standard", pd.DataFrame(rows, columns=REPORT_COLUMNS["report_original"]))


def test_origins_revisions_observation_time_and_atomic_concept_version():
    v1 = load_ontology().version
    v2 = "2" * 64
    sha = "a" * 64
    source = ReportSource("东方财富", "AP1", "原题", "机构", "2026-12-10", "url",
                          ("乙", "甲"), "industry", ("semiconductors", "semiconductor_equipment"),
                          observed_at="2026-12-11T08:00:00+08:00", ontology_version=v1)
    supplier = replace(source, source="供应商乙", info_code="a", authors=(),
                       concept_ids=("semiconductors",))

    with TemporaryDirectory() as folder:
        db = Path(folder) / "test.sqlite"
        port = DataPort(db)
        def write(*sources, path=None):
            return execute(ORIGINAL_DATASET, db, _batch(sha, *sources, path=path), mode="daily").written_rows

        assert write(source, supplier) == 1
        initial = port.list_report_originals(sha)[0]["origins"]
        a = {origin["source"]: origin for origin in initial}
        assert a["东方财富"]["observed_at"] == "2026-12-11T00:00:00+00:00"
        assert a["供应商乙"]["concept_ids"] == ["semiconductors"]
        equivalent = replace(source, authors=("甲", "乙", "乙"),
                             concept_ids=tuple(reversed(source.concept_ids)),
                             observed_at="2026-12-20T00:00:00+00:00", ontology_version=v2)
        assert write(equivalent) == 0
        # Do not let presentation order, indentation or unrelated new graph versions trigger updates.
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("UPDATE report_original SET origins=?",
                        (json.dumps(list(reversed(initial)), sort_keys=True, indent=2),))
        assert write(equivalent) == 0
        revised = replace(equivalent, title="修订", org="新机构", concept_ids=("semiconductors",))
        assert write(revised) == 1
        after = {origin["source"]: origin for origin in port.list_report_originals(sha)[0]["origins"]}
        assert after["东方财富"] == {**a["东方财富"], "title": "修订", "org": "新机构",
                              "concept_ids": ["semiconductors"], "ontology_version": v2}
        assert after["供应商乙"] == a["供应商乙"]
        changed_kind = replace(revised, report_type="market", concept_ids=(), ontology_version=None)
        assert write(changed_kind, path="repaired.pdf") == 1
        result = port.list_report_originals(sha)[0]
        assert result["relative_path"] == "repaired.pdf"
        old = next(item for item in result["origins"] if item["source"] == "东方财富")
        assert old["report_type"] == "market" and "concept_ids" not in old and "ontology_version" not in old


def test_legacy_origin_remains_without_observed_at_and_manual_read_unchanged():
    body = b"%PDF-test"
    sha = sha256(body).hexdigest()
    old = ReportSource("旧来源", "id", "题", "", "2026-12-09", "url")
    with TemporaryDirectory() as folder:
        db = Path(folder) / "test.sqlite"
        port = DataPort(db)
        execute(ORIGINAL_DATASET, db, _batch(sha, old), mode="daily")
        legacy = port.list_report_originals(sha)[0]["origins"][0]
        assert set(legacy) == {"source", "info_code", "title", "org", "date", "url"}
        new = replace(old, authors=("甲",), report_type="industry",
                      observed_at="2026-12-16T00:00:00+00:00")
        request = _batch(sha, new)
        assert execute(ORIGINAL_DATASET, db, request, mode="daily").written_rows == 1
        assert execute(ORIGINAL_DATASET, db, request, mode="daily").written_rows == 0
        current = port.list_report_originals(sha)[0]["origins"][0]
        assert current == {**legacy, "authors": ["甲"], "report_type": "industry"}
        registry = registration.load_registry(targets={"business": db})
        assert intake.submit("research", "business", kind="raw", content=body, format="pdf",
                             mode="commit", registry=registry).written_rows == 1
        assert port.read_report_file(sha) == body
        assert len(port.list_report_originals(sha)[0]["origins"]) == 2
