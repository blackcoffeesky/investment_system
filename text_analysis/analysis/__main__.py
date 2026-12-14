"""Run, inspect or export research analyses from a bound structured database."""

import argparse
import json
from pathlib import Path

from text_analysis.document_store import DocumentStore
from .reading import reading_client
from .site import export
from .index import prepare
from .pipeline import indexed_snapshot, run_legacy
from .store import listing


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    sub = parser.add_subparsers(dest="action", required=True)
    execute = sub.add_parser("run")
    execute.add_argument("sha256")
    execute.add_argument("--version", required=True)
    execute.add_argument("--original-db", type=Path, required=True)
    execute.add_argument("--budget", type=float, required=True)
    execute.add_argument("--image-limit", type=int, default=3)
    execute.add_argument("--force", action="store_true")
    execute.add_argument("--report-id")
    view = sub.add_parser("list")
    view.add_argument("--phase")
    view.add_argument("--sha256")
    view.add_argument("--config")
    site = sub.add_parser("export")
    site.add_argument("output", type=Path)
    site.add_argument("--phase")
    args = parser.parse_args()
    documents = DocumentStore(args.db)
    if args.action == "run":
        from datahub.port import DataPort
        from text_analysis.document_store import database_path

        originals = DataPort(args.original_db)
        database_path(args.db, originals.db_path)
        candidates = prepare(originals.list_report_originals(args.sha256))
        if args.report_id:
            candidates = [row for row in candidates if row["report_id"] == args.report_id]
        if len(candidates) != 1:
            parser.error("select an unambiguous source report with --report-id")
        result = run_legacy(
            args.db, documents, indexed_snapshot(candidates[0]), version=args.version,
            image_limit=args.image_limit, client=lambda log: reading_client(log, budget=args.budget),
            force=args.force, labels={"phase": "regular"},
        )
        print(json.dumps(result, ensure_ascii=False))
        return int(result["status"] != "complete")
    rows = listing(args.db, phase=args.phase)
    if args.action == "list":
        print(
            json.dumps(
                [
                    r
                    for r in rows
                    if (args.sha256 is None or (r.get("sha256") or (r.get("identity") or {}).get("sha256")) == args.sha256)
                    and (args.config is None or r["config_sha256"] == args.config)
                ],
                ensure_ascii=False,
            )
        )
    else:
        latest = {
            (r.get("sha256") or (r.get("identity") or {}).get("sha256")): r
            for r in rows if r["config"].get("mode") == "C"
        }
        export(latest.values(), documents, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
