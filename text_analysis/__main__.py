"""Parse, query, and migrate research PDF pages."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys

from datahub.port import DataPort


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--original-db", type=Path)
    parser.add_argument("--db", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("parse").add_argument("hash")
    commands.add_parser("pending").add_argument("--limit", type=int, default=20)
    query = commands.add_parser("query")
    query.add_argument("hash")
    query.add_argument("--parser-id")
    query.add_argument("--parser-version")
    query.add_argument("--page", type=int)
    commands.add_parser("migrate").add_argument("--drop", action="store_true")
    structured = commands.add_parser("structured")
    actions = structured.add_subparsers(dest="action", required=True)
    actions.add_parser("parse").add_argument("hash")
    for name in ("pending", "batch", "retry"):
        actions.add_parser(name).add_argument("--limit", type=int, default=20)
    actions.add_parser("versions").add_argument("hash")
    actions.add_parser("failures").add_argument("hash", nargs="?")
    view = actions.add_parser("query")
    view.add_argument("hash")
    view.add_argument("--version", required=True)
    view.add_argument("--page", type=int)
    view.add_argument("--block", type=int)
    view.add_argument("--diagnostic", action="store_true")
    image = actions.add_parser("image")
    image.add_argument("evidence_id")
    image.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        originals = DataPort(args.original_db)
        if args.command == "structured":
            return _structured(args, originals)
        from text_analysis.pages import ReportPages

        pages = ReportPages(originals, args.db)
        if args.command == "query":
            print(
                json.dumps(
                    pages.query(
                        args.hash,
                        parser_id=args.parser_id,
                        parser_version=args.parser_version,
                        page=args.page,
                    ),
                    ensure_ascii=False,
                )
            )
        elif args.command == "migrate":
            print(pages.migrate_legacy(drop=args.drop))
        else:
            failed = False
            for digest in (
                [args.hash] if args.command == "parse" else pages.pending(args.limit)
            ):
                try:
                    print(f"{digest} {pages.parse(digest)}")
                except (ValueError, OSError, sqlite3.Error) as exc:
                    print(f"{digest} {exc}", file=sys.stderr)
                    failed = True
            return int(failed)
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


def _structured(args, originals):
    from text_analysis.document_store import DocumentStore, database_path
    from text_analysis.ingestion import ReportIngestion
    from text_analysis.parsers.engine import PARSER_ID

    store = DocumentStore(database_path(args.db, originals.db_path))
    runner = ReportIngestion(originals, store)
    code = 0
    if args.action == "parse":
        result = runner.run_one(args.hash)
        code = int(result["state"] in {"partial", "failed"})
    elif args.action in {"pending", "batch"}:
        result = runner.pending(args.limit)
        if args.action == "batch":
            result = [runner.run_one(digest) for digest in result]
            code = int(any(row["state"] in {"partial", "failed"} for row in result))
    elif args.action == "retry":
        result = runner.retry(args.limit)
        code = int(any(row["state"] in {"partial", "failed"} for row in result))
    elif args.action == "versions":
        result = store.versions(args.hash)
    elif args.action == "failures":
        result = runner.failures(args.hash)
    elif args.action == "image":
        result = store.image(args.evidence_id, content=args.output is not None)
        if result and args.output is not None:
            args.output.write_bytes(result.pop("content"))
    else:
        if args.block is not None and (args.page is None or args.block < 1):
            raise ValueError(
                "--block requires a physical page and positive block order"
            )
        if args.block is None:
            result = store.query(
                args.hash,
                parser_id=PARSER_ID,
                parser_version=args.version,
                page=args.page,
                diagnostic=args.diagnostic,
            )
        else:
            result = store.block(
                args.hash,
                parser_id=PARSER_ID,
                parser_version=args.version,
                page=args.page,
                order=args.block,
                diagnostic=args.diagnostic,
            )
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result is None else code


if __name__ == "__main__":
    raise SystemExit(main())
