"""Import and query local research PDFs by their content identity."""

import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import sqlite3
from typing import Literal

from datahub.core.research import ReportSource, query_report, store_report
from datahub.parsers.pdf_text import DocumentText, parse_pdf


@dataclass(frozen=True)
class ImportResult:
    document: DocumentText
    status: Literal["stored", "already_stored", "open_failed", "partial", "storage_failed"]
    error: str | None = None


def import_report(db: Path, pdf: str | Path | bytes, source: ReportSource) -> ImportResult:
    if not source.source.strip() or not source.info_code.strip():
        raise ValueError("source and info_code are required")
    document = parse_pdf(pdf)
    if document.status == "open_failed":
        return ImportResult(document, "open_failed", document.error)
    if document.status == "partial":
        return ImportResult(document, "partial")
    try:
        inserted = store_report(db, document, source)
    except sqlite3.Error as exc:
        return ImportResult(document, "storage_failed", f"{type(exc).__name__}: {exc}")
    return ImportResult(document, "stored" if inserted else "already_stored")


def main() -> int:
    cli = argparse.ArgumentParser()
    cli.add_argument("--db", type=Path, required=True)
    actions = cli.add_subparsers(dest="action", required=True)
    ingest = actions.add_parser("import")
    ingest.add_argument("pdf", type=Path)
    for field in ("source", "info-code", "title", "org", "date", "url"):
        ingest.add_argument("--" + field, required=True)
    query = actions.add_parser("query")
    query.add_argument("sha256")
    query.add_argument("--parser-id")
    query.add_argument("--parser-version")
    query.add_argument("--page", type=int)
    args = cli.parse_args()
    if args.action == "import":
        source = ReportSource(args.source, args.info_code, args.title, args.org, args.date, args.url)
        result = import_report(args.db, args.pdf, source)
        ok = result.status in ("stored", "already_stored")
        payload = asdict(result)
        del payload["document"]["pages"]
        payload["failed_pages"] = [
            {"page_number": page.page_number, "status": page.status, "error": page.error}
            for page in result.document.pages if page.status == "failed"
        ]
    else:
        payload = query_report(args.db, args.sha256, parser_id=args.parser_id,
                               parser_version=args.parser_version, page=args.page)
        ok = payload is not None
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
