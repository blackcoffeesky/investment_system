"""Offline navigation of human-reviewed O1-A tags, not text classification."""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
import json
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast

from ontology import Ontology, load_ontology


class Sample(TypedDict):
    id: str
    split: Literal["design", "later"]
    query: Literal["chip", "power", "gold"]
    direct_ids: list[str]
    support: bool
    hbm_supply_demand: NotRequired[bool]
    gold_rate_evidence: NotRequired[Literal["text", "figure"]]


def samples() -> list[Sample]:
    return cast(list[Sample], json.loads(
        Path(__file__).with_name("o1a_navigation.json").read_text(encoding="utf-8")
    ))


def route(graph: Ontology, row: Sample) -> bool:
    direct = set(row["direct_ids"])
    visible = set(graph.expand(direct))
    if row["query"] == "chip":
        return "hbm" in direct and row.get("hbm_supply_demand", False)
    if row["query"] == "power":
        # Fixture direct IDs already exclude incidental mentions and related reading.
        return "energy_storage" in visible
    # A chart pair can qualify as comparison evidence, not causal evidence.
    return ({"gold", "real_interest_rate"} <= direct
            and row.get("gold_rate_evidence") in {"text", "figure"})


def summarize(graph: Ontology, rows: Iterable[Sample]) -> Counter[str]:
    return Counter(row["query"] for row in rows if route(graph, row))


def main() -> None:
    graph = load_ontology()
    rows = samples()
    print(f"Reviewed inputs: {len(rows)}")
    for row in rows:
        accepted = route(graph, row)
        print(f"{row['id']} {row['query']}/{row['split']} "
              f"{'candidate' if accepted else 'exclude'} "
              f"direct={','.join(row['direct_ids'])} "
              f"expanded={','.join(graph.expand(row['direct_ids']))} "
              f"comparison={row.get('gold_rate_evidence', '-')}")
    print(dict(sorted(summarize(graph, rows).items())))


def test_o1a_navigation_replays_39_reviewed_annotations():
    graph = load_ontology()
    rows = samples()
    assert len({row["id"] for row in rows}) == len(rows) == 39
    assert sum(row["split"] == "later" for row in rows) == 9
    for row in rows:
        assert route(graph, row) == row["support"], row["id"]
    assert summarize(graph, rows) == {"chip": 1, "power": 10, "gold": 4}
    comparisons = [row for row in rows if row.get("gold_rate_evidence") == "figure"]
    assert len(comparisons) == 1 and route(graph, comparisons[0])
    # The graph does not infer an asset or industry from an economic relationship.
    assert "gold" not in graph.expand(["real_interest_rate"])
    assert "energy_storage" not in graph.expand(["power_grid", "grid_equipment"])


if __name__ == "__main__":
    main()
