"""Parse, query, and migrate research PDF pages."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

from datahub.port import DataPort
from text_analysis.pages import ReportPages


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
    args = parser.parse_args()
    try:
        pages = ReportPages(DataPort(args.original_db), args.db)
        if args.command == "query":
            print(json.dumps(pages.query(args.hash, parser_id=args.parser_id,
                                         parser_version=args.parser_version, page=args.page), ensure_ascii=False))
        elif args.command == "migrate":
            print(pages.migrate_legacy(drop=args.drop))
        else:
            failed = False
            for digest in [args.hash] if args.command == "parse" else pages.pending(args.limit):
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


if __name__ == "__main__":
    raise SystemExit(main())
