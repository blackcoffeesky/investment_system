"""Build the source index, run legacy reading, or inspect and export saved results."""

import argparse
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3

from text_analysis.document_store import DocumentStore, database_path

from . import index, store
from .pipeline import indexed_snapshot, run_legacy
from .reading import reading_client
from .site import export, project


def copy_and_migrate(source: Path, target: Path):
    if not source.is_file() or source.resolve() == target.resolve():
        raise ValueError("use an existing source and a new isolated target")
    # Claim a new path before SQLite opens it; never overwrite an existing database.
    with target.open("xb"):
        pass
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(target)) as dst:
            src.backup(dst)
    return store.migrate(target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    sub = parser.add_subparsers(dest="action", required=True)
    execute = sub.add_parser("run", help="run legacy_full (not the new deep_read)")
    execute.add_argument("sha256")
    execute.add_argument("--version", required=True)
    execute.add_argument("--original-db", type=Path, required=True)
    execute.add_argument("--budget", type=float, required=True)
    execute.add_argument("--image-limit", type=int, default=3)
    execute.add_argument("--force", action="store_true")
    execute.add_argument("--report-id")
    scan = sub.add_parser("index-build")
    scan.add_argument("--original-db", type=Path, required=True)
    scan.add_argument("--version", help="optionally look up an exact parser header (no page decoding)")
    lookup = sub.add_parser("index-list")
    lookup.add_argument("--report-id")
    lookup.add_argument("--sha256")
    lookup.add_argument("--as-of", type=datetime.fromisoformat)
    lookup.add_argument("--history", action="store_true")
    view = sub.add_parser("list")
    view.add_argument("--phase")
    view.add_argument("--sha256")
    view.add_argument("--config")
    view.add_argument("--task")
    site = sub.add_parser("export")
    site.add_argument("output", type=Path)
    site.add_argument("--phase")
    migration = sub.add_parser("migrate-copy", help="create a new, isolated analysis database")
    migration.add_argument("--from-db", type=Path, required=True)
    args = parser.parse_args()

    def show(value):
        print(json.dumps(value, ensure_ascii=False))

    documents = DocumentStore(args.db)
    if args.action == "migrate-copy":
        show({"migrated": copy_and_migrate(args.from_db, args.db)})
        return 0
    if args.action == "index-list":
        show(index.listing(args.db, report_id=args.report_id, sha=args.sha256,
                           as_of=args.as_of, history=args.history))
        return 0
    if args.action in {"index-build", "run"}:
        from datahub.port import DataPort

        originals = DataPort(args.original_db)
        database_path(args.db, originals.db_path)
        if args.action == "index-build":
            show(index.refresh(args.db, originals, documents=documents, parser_version=args.version))
            return 0
        candidates = index.prepare(originals.list_report_originals(args.sha256))
        if args.report_id:
            candidates = [row for row in candidates if row["report_id"] == args.report_id]
        if len(candidates) != 1:
            parser.error("a registered, unambiguous report is required; select its source with --report-id")
        selected = candidates[0]
        observations = index.listing(args.db, report_id=selected["report_id"], sha=args.sha256)
        if observations and observations[0]["metadata_sha256"] == selected["metadata_sha256"]:
            selected = observations[0]
        result = run_legacy(
            args.db, documents, indexed_snapshot(selected), version=args.version,
            image_limit=args.image_limit, client=lambda log: reading_client(log, budget=args.budget),
            force=args.force, labels={"phase": "regular"},
        )
        show(result)
        return int(result["status"] != "complete")
    rows = store.listing(args.db, phase=args.phase)
    if args.action == "list":
        show([
            row for row in rows
            if (args.sha256 is None or args.sha256 == (row.get("sha256") or (row.get("identity") or {}).get("sha256")))
            and (args.config is None or row["config_sha256"] == args.config)
            and (args.task is None or row.get("task", "legacy_full") == args.task)
        ])
    else:
        export(project(index.listing(args.db), rows), documents, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
