"""Verify exact Phase 8 inputs/outputs by replaying recorded responses, without transport."""

import argparse
from collections import Counter
from hashlib import file_digest
import json
from pathlib import Path

from text_analysis.analysis.inputs import build
from text_analysis.analysis.model import BudgetError, JSONError, TransportError
from text_analysis.analysis.reading import CANDIDATE, SUMMARY, SYSTEM, analyze
from text_analysis.analysis.store import listing
from text_analysis.document_store import DocumentStore

PINS = {
    "eval.sqlite": "3e0480636b93577f2dd965ab75e0f59c38c9f9e03e99f07d2ce7ff75855020a0",
    "manifest.json": "6f15ec12dc4b002119d3eb550f3cf30ca80d8f0db0a1a44c9fd2e742d7280157",
    "frozen-config.json": "05168cb2ea03dac4880fc55127a7445dd249640055292c1a899fa219fc8f80c5",
    "cost.jsonl": "0ce57b6d0479258e85e3689edca99554f7f5066f5cb8066459118320d274268c",
    "runs.csv": "2a73ab6e7636f28f3fe0401c3907a49875024a6f1fc9ff155b5d13a3369f6d16",
    "reading/index.html": "831644c0017c9533fba5b9d0a43cdb73890b70a962a7c9f3b21516181664bfce",
}


def verify_files(work):
    for name, digest in PINS.items():
        with (work / name).open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"Phase 8 archive has changed: {name}")


def require_equal(actual, expected, field):
    if actual != expected:
        raise ValueError(f"Phase 8 replay differs: {field}")


def replay_one(docs, run):
    cfg, ident = run["config"], run["identity"]
    require_equal([SYSTEM, CANDIDATE, SUMMARY], cfg["prompts"], "base prompts")
    i, refs, assets, warnings = build(
        docs, ident["sha256"], version=ident["parser_version"],
        mode=cfg["mode"], image_limit=cfg["image_limit"],
    )
    require_equal(i, ident, "parse identity")
    require_equal(warnings, run["warnings"], "input warnings")
    require_equal({k: refs[k] for k in assets}, run["pictures"], "pictures")
    calls = iter(run["calls"])
    count = 0

    def response(purpose, material, allowed, pictures, prompt, ceiling):
        nonlocal count
        while True:
            call = next(calls, None)
            if call is None:
                if any(e["stage"] == purpose and e["failure"] == "budget" for e in run["diagnostics"]):
                    raise BudgetError("evaluation budget reached")
                raise AssertionError(f"unexpected replay request: {purpose}")
            count += 1
            require_equal(purpose, call["purpose"], "purpose")
            require_equal(list(allowed), call["refs"], "ordered reference whitelist")
            require_equal(list(pictures), call["images"], "ordered images")
            if "error" in call:
                error = call["error"]
                if call["attempt"] == 1 and error in {429, 500, 502, 503, 504, "URLError", "TimeoutError"}:
                    continue
                raise TransportError(f"API transport failure {error}")
            raw = call["response"]
            if call["finish"] != "stop":
                raise JSONError("incomplete model output", raw)
            try:
                return json.loads(raw)
            except (ValueError, TypeError):
                raise JSONError("invalid JSON object", raw) from None

    meta = {k: run["metadata"][k] for k in ("title", "org", "date", "category") if k in run["metadata"]}
    issues = []
    try:
        result = analyze(response, meta, refs, assets, chunk_chars=cfg["chunk_chars"], events=issues)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        require_equal(str(exc), run.get("error"), "terminal error")
        require_equal("failed", run["status"], "status")
    else:
        require_equal(result, run["result"], "complete result JSON")
        require_equal("review" if result.get("reader_review") else "complete", run["status"], "status")
    require_equal(issues, run["diagnostics"], "complete diagnostics JSON")
    require_equal(next(calls, None), None, "unused archived calls")
    return count


def replay(work):
    verify_files(work)
    db = work / "eval.sqlite"
    frozen = json.loads((work / "frozen-config.json").read_text(encoding="utf8"))
    chosen = {}
    for run in listing(db):
        meta, cfg = run["metadata"], run["config"]
        if meta.get("bench_config") != frozen or cfg["phase"] not in {
            "s8-formal", "s8-hold", "s8-fresh", "s8-contrast"
        }:
            continue
        chosen[cfg["phase"], meta["sample"], cfg["mode"]] = run
    phases = Counter(key[0] for key in chosen)
    require_equal(phases, {"s8-formal": 12, "s8-hold": 3, "s8-fresh": 3, "s8-contrast": 18}, "cohort")
    docs = DocumentStore(db)
    count = 0
    for key, row in chosen.items():
        try:
            count += replay_one(docs, row)
        except Exception as exc:
            raise RuntimeError(f"Phase 8 replay {key}: {exc}") from exc
    return {"runs": len(chosen), "calls": count, "by_phase": phases, "live_requests": 0}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    print(json.dumps(replay(parser.parse_args().work), ensure_ascii=False))
