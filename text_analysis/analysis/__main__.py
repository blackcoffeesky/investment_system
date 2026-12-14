"""Run, inspect or export research analyses from a bound structured database."""

import argparse
import json
from pathlib import Path

from text_analysis.document_store import DocumentStore
from .reading import reading_client
from .site import export
from .store import listing, run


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
        candidates = originals.list_report_originals(args.sha256)
        if not candidates:
            parser.error("original not registered")
        original = candidates[0]
        origin = next(iter(original.get("origins", [])), {})
        meta = dict(
            sha256=args.sha256,
            title=origin.get("title"),
            org=origin.get("org"),
            date=original.get("published_date"),
            url=origin.get("url"),
            category=origin.get("category"),
        )
        result = run(
            args.db,
            documents,
            meta,
            version=args.version,
            image_limit=args.image_limit,
            client=lambda log: reading_client(log, budget=args.budget),
            force=args.force,
            phase="regular",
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
                    if (args.sha256 is None or r["identity"]["sha256"] == args.sha256)
                    and (args.config is None or r["config_sha256"] == args.config)
                ],
                ensure_ascii=False,
            )
        )
    else:
        latest = {
            r["identity"]["sha256"]: r for r in rows if r["config"]["mode"] == "C"
        }
        export(latest.values(), documents, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
