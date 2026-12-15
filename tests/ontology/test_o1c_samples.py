"""Regression for the O1-C manually reviewed, separate navigation samples."""
import json
from pathlib import Path

from ontology import load_ontology


def test_o1c_replays_broad_and_primary_only_retrieval():
    root = Path(__file__).parent
    original = json.loads((root / "o1a_navigation.json").read_text(encoding="utf8"))
    fixture = json.loads((root / "o1c_samples.json").read_text(encoding="utf8"))
    reports = fixture["reports"]
    info_ids = {row["info_code"] for row in reports}
    assert len(reports) == len(info_ids) == 24 and not info_ids.intersection(row["id"] for row in original)

    graph = load_ontology()
    direct = {row["info_code"]: frozenset(row["primary"] + row["secondary"]) for row in reports}
    expanded = {info: frozenset(graph.expand(ids)) for info, ids in direct.items()}
    counts = [0, 0, 0, 0]  # direct relevant/irrelevant, expanded relevant/irrelevant
    narrow_noise = []
    for q in fixture["queries"]:
        target = q["target"]
        expected = set(q["expected"])
        assert expected <= info_ids
        d = {info for info, ids in direct.items() if target in ids}
        e = {info for info, ids in expanded.items() if target in ids}
        assert d <= e
        if q["intent"].startswith("全报告"):
            narrow_noise.append(e - expected)
            only_primary = {row["info_code"] for row in reports if target in graph.expand(row["primary"])}
            assert only_primary == expected
        else:
            assert e == expected
            for i, n in enumerate((len(d & expected), len(d - expected),
                                   len(e & expected), len(e - expected))):
                counts[i] += n
    assert counts == [7, 0, 16, 0]
    assert narrow_noise == [{"AP202612131832673689"}]
