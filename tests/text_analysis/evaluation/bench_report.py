"""Build offline stage-eight comparison artifacts from the isolated evaluation database."""

import argparse
from collections import Counter
from csv import DictReader, DictWriter
import json
from pathlib import Path

from text_analysis.document_store import DocumentStore
from .bench import display, Ledger, snapshot
from text_analysis.analysis.site import export
from text_analysis.analysis.store import listing


def all_citations(result):
    yield from result.get("summary_resolved", [])
    for k in ("claims", "risks", "figures"):
        for item in result.get(k, []):
            yield from item["resolved"]
    for item in result.get("quality", {}).values():
        yield from item["resolved"]
    for item in result.get("numbers", []):
        yield item["location"]


def locates(store, identity, ref):
    args = dict(parser_id=identity["parser_id"], parser_version=identity["parser_version"])
    if any(ref.get(k) != v for k, v in identity.items()):
        return False
    parsed = store.query(identity["sha256"], page=ref["page"], **args)
    found = store.block(identity["sha256"], page=ref["page"], order=ref["order"], **args)
    if not (parsed and found and parsed["payload_sha256"] == identity["payload_sha256"]):
        return False
    block = found["block"]
    if "evidence_id" in ref:
        saved = store.image(ref["evidence_id"], content=True)
        return bool(saved and saved["image_sha256"] == ref["image_sha256"]
                    and saved["page_number"] == ref["page"] and saved["block_order"] == ref["order"])
    if "row" in ref:
        raw = {(c["row"], c["column"]): c["text"] for c in block["cells"]}
        return all(raw.get((ref["row"], c["column"])) == c["value"] for c in ref["cells"])
    text = block.get("text", "")
    if "text_ref" in ref:
        return text[ref["start"]:ref["end"]] == ref["raw"]
    return text == ref["text"]


def write_csv(path, rows):
    if rows:
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)


def report(work, *, pages=False):
    db = work / "eval.sqlite"
    store = DocumentStore(db)
    active = snapshot(work)
    chosen = {}
    old = {}
    phases = {"s8-cal", "s8-formal", "s8-hold", "s8-fresh", "s8-contrast"}
    for run in listing(db):
        phase, sample, mode = run.get("labels", {}).get("phase", run["config"].get("phase")), run["metadata"]["sample"], run["config"]["mode"]
        if phase in phases and run["metadata"].get("bench_config") == active:
            chosen[(phase, sample, mode)] = run
        elif phase in {"calibration", "formal", "holdout"} and mode == "C":
            old[sample] = run
    metrics, comparison, audit, numbers = [], [], [], []
    samples = {}
    counts = Counter()
    for (phase, sample, mode), run in sorted(chosen.items()):
        result = run.get("result", {})
        item = display(run)
        item["phase"] = phase
        item["first_structure"] = any(c["purpose"] == "summary" and c.get("finish") == "stop" for c in run["calls"]) and not any(e["failure"] in {"contract", "json", "transport", "budget"} and not e["stage"].endswith("-repair") for e in run.get("diagnostics", []))
        item["citations"] = 0
        item["located"] = 0
        for ref in all_citations(result):
            item["citations"] += 1
            item["located"] += int(locates(store, run["identity"], ref))
        numeric = result.get("numbers", [])
        item["numbers"] = len(numeric)
        item["numeric_needs_review"] = sum(not x["risk"]["numeric_evidence"] for x in numeric)
        for i, number in enumerate(numeric, 1):
            where = number["location"]
            numbers.append(dict(sample=sample, phase=phase, mode=mode, number=i, value=number["value"],
                                unit=number["unit"], ref=number["ref"], page=where["page"],
                                block=where["order"], row=where.get("row"), column=number["column"],
                                located=locates(store, run["identity"], where),
                                review=not number["risk"]["numeric_evidence"]))
        item["claims"] = len(result.get("claims", []))
        item["category"] = result.get("category")
        item["quality_score"] = result.get("score")
        item["coverage"] = result.get("coverage")
        item["issues"] = json.dumps(item["issues"], ensure_ascii=False)
        metrics.append(item)
        counts[(phase, mode, item["status"])] += 1
        counts[(phase, mode, "first_strict")] += int(item["first"])
        counts[(phase, mode, "first_structure")] += int(item["first_structure"])
        if phase != "s8-contrast":
            samples[sample] = run
            audit.append(dict(sample=sample, phase=phase, title=run["metadata"].get("title"),
                              status=run["status"], result=result))
            if sample in old:
                prior = display(old[sample])
                comparison.append(dict(sample=sample, phase=phase, old_status=prior["status"],
                                       old_first=prior["first"], old_error=prior["error"],
                                       new_status=item["status"], new_first=item["first"],
                                       new_issue_or_error=item["error"] or item["issues"],
                                       old_calls=prior["calls"], new_calls=item["calls"],
                                       old_tokens=prior["input"] + prior["output"],
                                       new_tokens=item["input"] + item["output"], peak_usd=item["usd"],
                                       located=item["located"], citations=item["citations"]))
    write_csv(work / "runs.csv", metrics)
    write_csv(work / "numeric-source-check.csv", numbers)
    write_csv(work / "new-old.csv", comparison)
    (work / "audit-material.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2),
                                             encoding="utf8")
    cost = Ledger(work / "cost.jsonl", 5.0).totals()
    summary = dict(counts={":".join(k): v for k, v in sorted(counts.items())},
                   total_models_usd=cost[0], pending_reserved_usd=cost[1])
    (work / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                      encoding="utf8")
    if pages:
        audit_path = work / "content-audit.csv"
        if audit_path.exists():
            with audit_path.open(encoding="utf-8-sig", newline="") as stream:
                flagged = {row["sample"] for row in DictReader(stream) if row["support"] != "supported"}
            for k in flagged & samples.keys():
                if samples[k].get("result"):
                    samples[k] = dict(samples[k], status="review", reader_preview=True)
        export(samples.values(), store, work / "reading")
        (work / "reading-index.json").write_text(json.dumps({sample: dict(run=r["run_id"], status=r["status"]) for sample, r in samples.items()}, ensure_ascii=False, indent=2), encoding="utf8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("work", type=Path)
    cli.add_argument("--pages", action="store_true")
    args = cli.parse_args()
    report(args.work, pages=args.pages)
