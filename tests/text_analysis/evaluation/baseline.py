"""Replay the pinned 7B–7E failure baseline locally. Never calls a model."""

from collections import Counter
from hashlib import file_digest
import json
from pathlib import Path
import subprocess
import sys
from types import ModuleType

from text_analysis.document_store import DocumentStore
from text_analysis.analysis.store import listing

REV = "70a921dd3a9a1dd14e65abfd2ef73d0126812d14"
PINS = {'eval.sqlite': 'c3ff74f9582f8070e6b26a32e53311be433ce4790f0d7cb94b6766339f5109c8', 'manifest.json': '204d84133146de8cc074346e8ed2b6a60f79cef14d4efbb40ef7b2bb4a7970ea', 'metrics.csv': 'd08b97fa922d8f4db19c9ba0176d15c24ac8ddacc0e51c3a0d15e634198bf17b', 'formal-confirmed.log': '6e3bfdac052886fa6592ca82446949732750e980ec9a7137acde57e9b8a0f9a9', 'calibration-confirmed.log': '4c02de9809607f3b6edc29366b5966f800d7412e0096c1a637a76b06c0e487ba', 'holdout-confirmed.log': 'e8c381366257fbf533f68d24e0600ae5fa566433c4c479d6989d4267dd03246a'}
SAMPLES = {"5", "8", "11", "15", "24", "26", "28", "37", "23"}


def frozen(name):
    module = ModuleType("text_analysis.analysis." + name)
    module.__package__ = "text_analysis.analysis"
    payload = subprocess.check_output(
        ["git", "show", f"{REV}:text_analysis/analysis/{name}.py"]
    )
    exec(compile(payload, f"{REV}:{name}.py", "exec"), module.__dict__)
    return module


def replay(directory):
    for filename, digest in PINS.items():
        with (directory / filename).open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"baseline checksum mismatch: {filename}")
    db = directory / "eval.sqlite"
    runs = listing(db)
    parsed = DocumentStore(db)
    old = sys.modules.get("text_analysis.analysis.inputs")
    inputs = frozen("inputs")
    sys.modules[inputs.__name__] = inputs
    try:
        validator = frozen("evaluate")
    finally:
        if old is None:
            del sys.modules[inputs.__name__]
        else:
            sys.modules[inputs.__name__] = old
    results = []
    for phase in ("formal", "calibration"):
        chosen = {
            r["metadata"]["sample"]: r for r in runs
            if r["config"]["phase"] == phase and r["config"]["mode"] == "C"
        }
        for sample, run in chosen.items():
            if sample not in SAMPLES or run["status"] != "failed":
                continue
            ident = run["identity"]
            snapshot, refs, _, warnings = inputs.build(
                parsed, ident["sha256"], version=ident["parser_version"],
                image_limit=run["config"]["image_limit"],
            )
            if snapshot != ident:
                raise ValueError("baseline identity mismatch")
            calls = []
            for call in run["calls"]:
                error = None
                if call.get("finish") != "stop":
                    raise ValueError("unexpected non-stop response")
                allowed = {ref: refs[ref] for ref in call["refs"]}
                try:
                    reply = json.loads(call["response"])
                    validate = (
                        validator.candidate if call["purpose"].startswith("chunk")
                        else validator.validate
                    )
                    validate(reply, allowed)
                except (ValueError, KeyError, TypeError, AttributeError) as exc:
                    error = str(exc)
                calls.append({"purpose": call["purpose"], "error": error})
            if calls[-1]["error"] != run["error"]:
                raise ValueError(f"did not reproduce expected failure: {sample}")
            results.append({
                "sample": sample, "phase": phase, "run_id": run["run_id"],
                "calls": calls, "input_warnings": Counter(w["reason"] for w in warnings),
            })
    if {r["sample"] for r in results} != SAMPLES:
        raise ValueError("missing baseline samples")
    return {
        "revision": REV, "sha256": PINS, "runs": len(runs),
        "calls": sum(len(r["calls"]) for r in runs),
        "estimated_peak_usd": sum(c.get("usd_peak", 0) for r in runs for c in r["calls"]),
        "results": results,
    }


if __name__ == "__main__":
    print(json.dumps(replay(Path(sys.argv[1])), ensure_ascii=False, indent=2))
