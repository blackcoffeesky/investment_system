"""Isolated, budget-capped research-reading evaluation (not a production command)."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from hashlib import sha256
import json
import os
from pathlib import Path
from threading import RLock
from uuid import uuid4

from text_analysis.document_store import DocumentStore
from text_analysis.analysis.model import BudgetError, MODEL, TransportError
from text_analysis.analysis.reading import reading_client
from text_analysis.analysis.store import listing
from text_analysis.analysis.pipeline import run_legacy

CAL = {"0", "1", "23", "35"}
FORMAL = {"3", "4", "5", "8", "11", "15", "18", "24", "26", "28", "29", "37"}
HOLD = {"extra62", "extra75", "extra189"}
FRESH = {"fresh203", "fresh208", "fresh220"}
CONTRAST = {"4", "5", "8", "18", "28", "29"}
MODEL_FILES = ("contract.py", "model.py", "reading.py", "inputs.py", "numbers.py", "store.py", "pipeline.py")
CEILING = 5.0


def digest(data):
    return sha256(data).hexdigest()


class Ledger:
    """A pending reservation counts toward the cap even if execution is interrupted."""

    def __init__(self, path, limit):
        self.path = path
        self.limit = limit
        self._lock = RLock()
        self.stopped = False
        self.balance_unavailable = False

    def totals(self):
        with self._lock:
            return self._totals()

    def _totals(self):
        entries = {}
        if self.path.exists():
            for line in self.path.read_text(encoding="utf8").splitlines():
                event = json.loads(line)
                entries[event["id"]] = event
        return (
            sum(e["usd"] for e in entries.values() if e["kind"] == "settled"),
            sum(e["usd"] for e in entries.values() if e["kind"] == "reserved"),
        )

    def _log(self, identifier, kind, usd):
        with self.path.open("a", encoding="utf8") as stream:
            stream.write(json.dumps(dict(id=identifier, kind=kind, usd=usd)) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def reserve(self, usd):
        with self._lock:
            if self.balance_unavailable:
                raise TransportError('API transport failure 402 (account suspended for this batch)')
            if self.stopped or sum(self._totals()) + usd >= self.limit:
                self.stopped = True
                raise BudgetError("cumulative evaluation budget reached")
            identifier = uuid4().hex
            self._log(identifier, "reserved", usd)
            return identifier

    def settle(self, call):
        identifier = call.get("reservation")
        if identifier:
            with self._lock:
                self._log(identifier, "settled", call.get("usd_peak", call.get("reserved_usd")))
                if call.get("error") == 402:
                    self.balance_unavailable = True


def snapshot(work):
    module = Path(__file__).resolve().parents[2] / "text_analysis" / "analysis"
    return dict(model=MODEL, manifest=digest((work / "manifest.json").read_bytes()),
                code={name: digest((module / name).read_bytes()) for name in MODEL_FILES},
                peak_usd_per_million=[.006, .30, 1.20])


def display(run):
    call = run["calls"]
    return dict(
        sample=run["metadata"]["sample"], mode=run["config"]["mode"], run=run["run_id"],
        status=run["status"], error=run.get("error"),
        first=run["status"] == "complete" and not any("repair" in c["purpose"] for c in call),
        images=sum(len(c["images"]) for c in call), calls=len(call),
        seconds=round(sum(c["seconds"] for c in call), 3),
        input=sum(c.get("usage", {}).get("prompt_tokens", 0) for c in call),
        output=sum(c.get("usage", {}).get("completion_tokens", 0) for c in call),
        usd=round(sum(c.get("usd_peak", c.get("reserved_usd", 0)) for c in call), 7),
        issues=[dict(stage=e["stage"], failure=e["failure"], path=e["path"], reason=e["reason"])
                for e in run.get("diagnostics", [])],
    )


def evaluate(work, action, *, retry=False, limit=CEILING):
    db = work / "eval.sqlite"
    manifest = json.loads((work / "manifest.json").read_text(encoding="utf8"))
    if not db.is_file() or not (0 < limit <= CEILING):
        raise ValueError("isolated evaluation database and budget of at most $5 required")
    freeze = work / "frozen-config.json"
    active = snapshot(work)
    if action == "freeze":
        seen = {r["metadata"]["sample"] for r in listing(db, phase="s8-cal")
                if r.get("metadata", {}).get("bench_config") == active}
        if seen != CAL:
            raise ValueError("calibrate all four samples with current configuration before freeze")
        with freeze.open("x", encoding="utf8") as stream:
            json.dump(active, stream, ensure_ascii=False, indent=2)
        return
    if action != "cal" and json.loads(freeze.read_text(encoding="utf8")) != active:
        raise ValueError("not the frozen calibration configuration")
    if action == "cal" and freeze.exists():
        raise ValueError("calibration is frozen")
    if not os.environ.get("DeepSeek_API_KEY"):
        raise ValueError("DeepSeek_API_KEY must be supplied by the operator")
    samples = {"cal": CAL, "formal": FORMAL, "hold": HOLD, "fresh": FRESH, "contrast": CONTRAST}[action]
    chosen = {r["sample"]: r for r in manifest if r["sample"] in samples}
    if set(chosen) != samples:
        raise ValueError("evaluation manifest is incomplete")
    phase = "s8-" + action
    modes = ("A", "B", "C") if action == "contrast" else ("C",)
    existing = {(r["metadata"]["sample"], r["config"]["mode"]): r
                for r in listing(db, phase=phase)
                if r["metadata"].get("bench_config") == active}
    ledger = Ledger(work / "cost.jsonl", limit)
    with (work / "bench.lock").open("x", encoding="ascii") as lock:
        lock.write(str(os.getpid()))
    try:
        def evaluate_one(sample, mode):
            old = existing.get((sample, mode))
            if old and not retry:
                return old
            if ledger.balance_unavailable:
                raise TransportError("API transport failure 402 (stopped remaining jobs)")
            if ledger.stopped or sum(ledger.totals()) >= limit:
                raise BudgetError("cumulative evaluation budget reached")

            def client(log):
                def settled(call):
                    ledger.settle(call)
                    log(call)
                return reading_client(settled, budget=limit, reserve=ledger.reserve)

            metadata = dict(chosen[sample], bench_config=active)
            source = metadata.get("info_code") or metadata["sha256"]
            snap = dict(report_id=f"evaluation:{source}", sha256=metadata["sha256"], metadata=metadata)
            return run_legacy(db, DocumentStore(db), snap, mode=mode, client=client,
                              force=True, chunk_chars=10_000_000 if action == "contrast" else 28_000,
                              labels={"phase": phase})

        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(evaluate_one, sample, mode) for sample in sorted(samples) for mode in modes]
            for job in as_completed(futures):
                row = job.result()
                print(json.dumps(display(row), ensure_ascii=False), flush=True)
                if any(e["failure"] == "budget" for e in row.get("diagnostics", [])):
                    raise BudgetError("cumulative evaluation budget reached")
        if ledger.balance_unavailable:
            raise TransportError("API transport failure 402 (no further requests sent)")
    finally:
        (work / "bench.lock").unlink()
        print(json.dumps(dict(total_usd=ledger.totals()[0], unsettled_usd=ledger.totals()[1])),
              flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("action", choices=("cal", "freeze", "formal", "hold", "fresh", "contrast"))
    parser.add_argument("--limit", type=float, default=CEILING)
    parser.add_argument("--retry", action="store_true")
    args = parser.parse_args()
    evaluate(args.work, args.action, retry=args.retry, limit=args.limit)


if __name__ == "__main__":
    main()
