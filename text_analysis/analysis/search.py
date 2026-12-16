"""Read-only classification navigation over source index snapshots."""

from datetime import date
from pathlib import Path

from ontology import load_ontology

from . import index


def listing(
    db: Path, *, report_id=None, sha=None, as_of=None, history=False,
    concept_id: str | None = None, include_descendants: bool = False,
    report_type: str | None = None, org: str | None = None,
    published_from: date | None = None, published_to: date | None = None,
    unassigned: bool = False, concept_conflict: bool = False,
    ontology_config: Path | None = None,
):
    """Filter observations after selecting heads; never resurrect a superseded match."""
    if sum((concept_id is not None, unassigned, concept_conflict)) > 1:
        raise ValueError("concept, unassigned and concept conflict are mutually exclusive")
    if include_descendants and concept_id is None:
        raise ValueError("include descendants requires a concept")
    if published_from and published_to and published_from > published_to:
        raise ValueError("publication date range is reversed")
    targets: set[str] = set()
    expansion_version = None
    if concept_id is not None:
        graph = load_ontology(ontology_config)
        try:
            graph.get(concept_id)
        except KeyError as exc:
            raise ValueError(f"unknown concept ID: {concept_id}") from exc
        targets.add(concept_id)
        if include_descendants:
            targets.update(graph.descendants(concept_id))
            expansion_version = graph.version

    results = []
    for row in index.listing(db, report_id=report_id, sha=sha, as_of=as_of, history=history):
        if report_type is not None and row.get("report_type") != report_type:
            continue
        if org is not None and row.get("org") != org:
            continue
        day = row.get("published_date")
        if published_from and (not day or day < published_from.isoformat()):
            continue
        if published_to and (not day or day > published_to.isoformat()):
            continue
        conflict = "source_concept_ids" in (row.get("conflicts") or ())
        direct = set(row.get("source_concept_ids") or ())
        status = "conflict" if conflict else "assigned" if direct else "unassigned"
        if (unassigned and status != "unassigned") or (concept_conflict and not conflict):
            continue
        match = None
        if concept_id is not None:
            matched = sorted(direct & targets) if not conflict else []
            if not matched:
                continue
            match = {
                "concept_id": concept_id,
                "reason": "direct" if concept_id in matched else "descendant",
                "matched_direct_ids": matched,
                "assigned_ontology_version": row.get("source_ontology_version"),
                "expansion_ontology_version": expansion_version,
            }
        results.append(dict(row, source_concept_status=status, concept_match=match))
    return results
