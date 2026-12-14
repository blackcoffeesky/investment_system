"""Verify matched A/B/C inputs and export evidence for source review."""

import argparse
import json
from pathlib import Path

from .bench import CONTRAST, display, snapshot
from text_analysis.analysis.store import listing


def compare(rows):
    modes = {r["config"]["mode"]: r for r in rows}
    if set(modes) != {"A", "B", "C"} or len(rows) != 3:
        raise ValueError("matched A/B/C runs required")
    canonical = modes["A"]
    signatures = {}
    for mode, row in modes.items():
        comparable = {k: v for k, v in row["config"].items() if k != "mode"}
        if (row["identity"] != canonical["identity"] or row["model"] != canonical["model"]
                or row["metadata"] != canonical["metadata"]
                or comparable != {k: v for k, v in canonical["config"].items() if k != "mode"}):
            raise ValueError("analysis context differed outside assigned modalities")
        request = next((c for c in row["calls"] if c["purpose"] == "summary"), None)
        if request is None:
            raise ValueError("missing initial summary request")
        signatures[mode] = {prefix: tuple(k for k in request["refs"] if k.startswith(prefix))
                            for prefix in ("T", "B", "N", "F")}
        if signatures[mode]["F"] != tuple(request["images"]):
            raise ValueError("image references must match transmitted images")
        if mode != "C" and request["images"]:
            raise ValueError("unexpected image in control")
    for prefix in ("T", "N"):
        if not signatures["A"][prefix] == signatures["B"][prefix] == signatures["C"][prefix]:
            raise ValueError("text or text-derived numeric candidate changed")
    if signatures["A"]["B"] or signatures["B"]["B"] != signatures["C"]["B"]:
        raise ValueError("table evidence not matched in B and C")
    report = {}
    for mode, row in modes.items():
        result = row.get("result", {})
        report[mode] = dict(
            metrics=display(row), summary=result.get("summary"),
            claims=result.get("claims", []), figures=result.get("figures", []),
            scope={k: len(v) for k,v in signatures[mode].items()},
        )
    return report


def review(work):
    active = snapshot(work)
    chosen = {}
    for r in listing(work / "eval.sqlite", phase="s8-contrast"):
        if r["metadata"].get("bench_config") == active:
            chosen[(r["metadata"]["sample"], r["config"]["mode"])] = r
    output = {
        sample: compare([row for (name, _), row in chosen.items() if name == sample])
        for sample in sorted(CONTRAST)
    }
    with (work / "contrast-material.json").open("w", encoding="utf8") as stream:
        json.dump(output, stream, ensure_ascii=False, indent=2)
    for sample, entry in output.items():
        print(sample, {mode:(value["metrics"]["status"],value["scope"])
                       for mode,value in entry.items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    review(parser.parse_args().work)
