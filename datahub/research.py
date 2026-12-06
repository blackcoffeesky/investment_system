"""Query committed research PDF extractions."""

import argparse
import json
from pathlib import Path

from datahub.core.research import query_report


def main() -> int:
    cli = argparse.ArgumentParser()
    cli.add_argument("--db", type=Path, required=True)
    actions = cli.add_subparsers(dest="action", required=True)
    query = actions.add_parser("query")
    query.add_argument("sha256")
    query.add_argument("--parser-id")
    query.add_argument("--parser-version")
    query.add_argument("--page", type=int)
    args = cli.parse_args()
    payload = query_report(args.db, args.sha256, parser_id=args.parser_id,
                           parser_version=args.parser_version, page=args.page)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())
