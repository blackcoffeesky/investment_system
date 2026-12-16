"""Plan, reuse, execute and record independent analysis tasks."""

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
from uuid import uuid4

from . import store
from .inputs import IDENTITY, build
from .model import MODEL, TEMPERATURE, THINKING
from .reading import CANDIDATE, CATEGORIES, LIMITS, SUMMARY, SYSTEM, WEIGHTS, analyze, request_suffix

RESERVED_TASKS = ("rating", "brief", "deep_read")


@dataclass(frozen=True)
class Task:
    name: str
    version: str
    output_version: str
    source_fields: tuple[str, ...]
    needs_parse: bool


LEGACY = Task("legacy_full", "research-reading-3", "legacy/3",
              ("title", "org", "date", "category"), True)


def fingerprint(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                             allow_nan=False).encode("utf8")).hexdigest()


def run_task(db: Path, documents, snapshot, task: Task, config, execute, *,
             parser_version=None, force=False, labels=None):
    """Call execute only on cache misses; it performs evidence loading and task validation."""
    report_id = snapshot["report_id"]
    metadata = snapshot["metadata"]
    digest = snapshot.get("sha256")
    consumed = {k: metadata[k] for k in task.source_fields if k in metadata}
    head = (
        documents.head(digest, parser_id="text_analysis.layout", parser_version=parser_version)
        if task.needs_parse and digest and parser_version else None
    )
    complete = (head and head["state"] == "complete"
                and re.fullmatch(r"[a-f0-9]{64}", head.get("payload_sha256", "")))
    identity = {k: head[k] for k in IDENTITY} if complete else None
    key = dict(
        report_id=report_id, task=task.name, task_version=task.version,
        output_version=task.output_version,
        input_sha256=fingerprint(dict(source=consumed, parse=identity)),
        config_sha256=fingerprint(config),
    )
    if not force and (not task.needs_parse or identity):
        previous = store.reusable(db, **key)
        if previous is not None:
            return dict(previous, reused=True)
    store.validate_writable_schema(db)
    record: dict = dict(
        **key, run_id=uuid4().hex, index_id=snapshot.get("index_id"), sha256=digest,
        identity=identity, metadata=metadata, config=config, labels=dict(labels or {}),
        model=config.get("model"), calls=[], diagnostics=[], status="failed",
    )
    try:
        if task.needs_parse and identity is None:
            raise ValueError("complete exact-version snapshot required")
        outcome = execute(record, identity, consumed)
        if outcome not in {"complete", "review", "unconfirmed", "failed"}:
            raise ValueError("unknown task execution status")
        record["status"] = outcome
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        record["error"] = str(exc)
        record["status"] = "failed"
    record["observed_models"] = sorted({c["model"] for c in record["calls"] if c.get("model")})
    record["reuse_allowed"] = all(name == record["model"] for name in record["observed_models"])
    store.append(db, record)
    return record


def indexed_snapshot(index):
    """Project only the legacy reading inputs, not source concept/index metadata.

    Historical snapshots can still supply the legacy free-text category. New
    structured report types are not silently promoted into the old prompt.
    """
    return dict(
        report_id=index["report_id"], sha256=index["sha256"], index_id=index.get("index_id"),
        metadata=dict(title=index["title"], org=index["org"], date=index["published_date"],
                      category=index.get("source_category"), url=index["url"]),
    )


def run_legacy(db: Path, documents, snapshot, *, client, version="1", mode="C",
               image_limit=3, chunk_chars=28000, force=False, labels=None):
    if mode not in {"A", "B", "C"} or not 0 <= image_limit <= 3 or chunk_chars < 1:
        raise ValueError("invalid legacy evidence policy")
    cfg = dict(
        mode=mode, image_limit=image_limit, chunk_chars=chunk_chars, model=MODEL,
        thinking=THINKING, temperature=TEMPERATURE, version=LEGACY.version,
        prompts=[SYSTEM, CANDIDATE, SUMMARY, request_suffix("summary"), request_suffix("chunk")],
        categories=list(CATEGORIES), weights=WEIGHTS, limits=LIMITS, evidence_policy="legacy-tbfn/1",
    )

    def execute(record, identity, consumed):
        current, refs, assets, warnings = build(
            documents, snapshot["sha256"], version=version, mode=mode, image_limit=image_limit,
        )
        if current != identity:
            raise ValueError("parser snapshot changed after the reuse check")
        record["warnings"] = warnings
        record["pictures"] = {k: refs[k] for k in assets}
        result = analyze(client(record["calls"].append), consumed, refs, assets,
                         chunk_chars=chunk_chars, events=record["diagnostics"])
        record["result"] = result
        if result.get("reader_review"):
            record["reader_preview"] = True
            return "review"
        return "complete"

    return run_task(db, documents, snapshot, LEGACY, cfg, execute, parser_version=version,
                    force=force, labels=labels)
