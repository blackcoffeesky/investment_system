"""Persist immutable analysis runs and reuse complete matching results."""

from contextlib import closing
from hashlib import sha256
import json
import sqlite3
from uuid import uuid4

from .model import MODEL
from .reading import SUMMARY, SYSTEM, CANDIDATE, analyze
from .inputs import build


def run(
    db,
    documents,
    metadata,
    *,
    mode="C",
    image_limit=3,
    version="1",
    client,
    force=False,
    phase="formal",
    chunk_chars=28000,
    context=None,
):
    digest = metadata["sha256"]
    identity, refs, assets, warnings = build(
        documents, digest, version=version, mode=mode, image_limit=image_limit
    )
    cfg = dict(
        mode=mode,
        image_limit=image_limit,
        version="research-reading-3",
        phase=phase,
        prompts=[SYSTEM, CANDIDATE, SUMMARY],
        chunk_chars=chunk_chars,
        context=context,
        thinking="disabled",
        temperature=0,
    )
    cfg_hash = sha256(
        json.dumps(cfg, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    with closing(sqlite3.connect(db, timeout=30)) as con, con:
        con.execute("""CREATE TABLE IF NOT EXISTS report_analysis(
            run_id TEXT PRIMARY KEY, sha256 TEXT NOT NULL, parser_id TEXT NOT NULL,
            parser_version TEXT NOT NULL, payload_sha256 TEXT NOT NULL, model TEXT NOT NULL,
            config_sha256 TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
            record TEXT NOT NULL)""")
        con.execute("""CREATE INDEX IF NOT EXISTS analysis_lookup ON report_analysis(
            sha256, parser_id, parser_version, payload_sha256, model, config_sha256, status, created_at)""")
        key = (*identity.values(), MODEL, cfg_hash)
        if not force:
            row = con.execute(
                """SELECT record FROM report_analysis WHERE sha256=? AND parser_id=? AND
                parser_version=? AND payload_sha256=? AND model=? AND config_sha256=? AND status='complete'
                ORDER BY created_at DESC LIMIT 1""",
                key,
            ).fetchone()
            if row:
                return dict(json.loads(row[0]), reused=True)
    record: dict = dict(
        run_id=uuid4().hex,
        identity=identity,
        config=cfg,
        config_sha256=cfg_hash,
        metadata=metadata,
        model=MODEL,
        warnings=warnings,
        calls=[],
        diagnostics=[],
        pictures={k: refs[k] for k in assets},
        status="failed",
    )
    try:
        record["result"] = analyze(
            client(record["calls"].append),
            {k: metadata[k] for k in ("title", "org", "date", "category") if k in metadata},
            refs, assets, chunk_chars=chunk_chars, events=record["diagnostics"]
        )
        if record["result"].get("reader_review"):
            record["status"] = "review"
            record["reader_preview"] = True
        else:
            record["status"] = "complete"
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        record["error"] = str(exc)
    with closing(sqlite3.connect(db, timeout=30)) as con, con:
        con.execute(
            """INSERT INTO report_analysis VALUES (?,?,?,?,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'),?)""",
            (
                record["run_id"],
                *key,
                record["status"],
                json.dumps(record, ensure_ascii=False, allow_nan=False),
            ),
        )
    return record


def listing(db, *, phase=None):
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        rows = [
            json.loads(row[0])
            for row in con.execute(
                "SELECT record FROM report_analysis ORDER BY created_at,run_id"
            )
        ]
    return [r for r in rows if phase is None or r["config"]["phase"] == phase]
