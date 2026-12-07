"""Migrate research storage on a new SQLite backup, leaving the input database intact."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from datahub.core.conn import connection
from datahub.core.metadata_maintenance import update_report_metadata
from datahub.core.schema import REPORT_FILE_DDL, ensure_scan_columns
from datahub.sources.crawlers.eastmoney import MAX_PDF_BYTES, original_directory, publish_pdf


_RETIRED = ("legacy_report_page", "report_parse", "report_source", "legacy_report_original", "report_sync")


def legacy_reports(con: sqlite3.Connection) -> bool:
    columns = {row[1] for row in con.execute("PRAGMA table_info(report_original)")}
    return bool(columns and "relative_path" not in columns)


def _convert_legacy(con: sqlite3.Connection, files: dict[str, tuple[str, int]]) -> tuple[int, int]:
    """Convert legacy report tables on a copy in the caller's explicit transaction.

    files maps known hashes to verified relative paths and byte counts.
    """
    if not con.in_transaction or not legacy_reports(con):
        raise ValueError("迁移需要由调用方开启旧版研报副本事务")
    if con.execute("""
        SELECT 1 FROM report_parse v LEFT JOIN report_page p
          USING (sha256, parser_id, parser_version)
        GROUP BY v.sha256, v.parser_id, v.parser_version, v.page_count
        HAVING COUNT(p.page_number) != v.page_count OR MIN(p.page_number) != 1
          OR MAX(p.page_number) != v.page_count
    """).fetchone():
        raise ValueError("旧库存在不完整的解析版本")
    for table in ("report_original", "report_page"):
        con.execute(f"ALTER TABLE {table} RENAME TO legacy_{table}")
    for ddl in REPORT_FILE_DDL:
        con.execute(ddl)
    total = found = 0
    for (digest,) in con.execute("SELECT sha256 FROM legacy_report_original"):
        origins = [dict(zip(("source", "info_code", "title", "org", "date", "url"), row))
                   for row in con.execute(
                       "SELECT source, info_code, title, org, date, url FROM report_source "
                       "WHERE sha256=? ORDER BY source, info_code", (digest,))]
        date = min((origin["date"] for origin in origins if origin["date"]), default=None)
        path, size = files.get(digest, (None, None))
        con.execute("INSERT INTO report_original VALUES (?, ?, ?, ?, ?)",
                    (digest, path, size, date, json.dumps(origins, ensure_ascii=False)))
        total += 1
        found += path is not None
    inserted = con.execute("""
        INSERT INTO report_page
        SELECT p.sha256, p.parser_id, p.parser_version, p.page_number, p.text, p.status, v.page_count
        FROM legacy_report_page p JOIN report_parse v USING (sha256, parser_id, parser_version)
    """).rowcount
    if inserted != con.execute("SELECT COUNT(*) FROM legacy_report_page").fetchone()[0]:
        raise ValueError("旧库存在未登记版本的页")
    unmatched = con.execute("""
        SELECT sha256, source, info_code, title, org, date, url FROM report_source
        EXCEPT
        SELECT o.sha256, json_extract(j.value, '$.source'), json_extract(j.value, '$.info_code'),
               json_extract(j.value, '$.title'), json_extract(j.value, '$.org'),
               json_extract(j.value, '$.date'), json_extract(j.value, '$.url')
        FROM report_original o, json_each(o.origins) j
    """).fetchone()
    if unmatched or con.execute("""
        SELECT p.sha256, p.parser_id, p.parser_version, p.page_number, p.text, p.status, v.page_count
        FROM legacy_report_page p JOIN report_parse v USING (sha256, parser_id, parser_version)
        EXCEPT SELECT sha256, parser_id, parser_version, page_number, text, status, page_count FROM report_page
    """).fetchone():
        raise ValueError("旧库出处或页面对照失败")
    return total, found



def convert_copy(con: sqlite3.Connection, files: dict[str, tuple[str, int]]) -> dict:
    """Convert an already isolated copy in the caller's transaction."""
    if not con.in_transaction:
        raise ValueError("须先开启迁移写事务")
    existing = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    legacy = legacy_reports(con)
    old_window = None
    if "report_sync" in existing:
        if con.execute("SELECT 1 FROM report_sync WHERE source_id!='eastmoney_research'").fetchone():
            raise ValueError("旧游标包含未知来源")
        row = con.execute("SELECT window_start FROM report_sync WHERE source_id='eastmoney_research'").fetchone()
        if row:
            old_window = date.fromisoformat(row[0]).isoformat()
    if legacy:
        total, found = _convert_legacy(con, files)
    else:
        for ddl in REPORT_FILE_DDL:
            con.execute(ddl)
        total = con.execute("SELECT COUNT(*) FROM report_original").fetchone()[0]
        found = 0
        for (digest,) in con.execute("SELECT sha256 FROM report_original"):
            path, size = files.get(digest, (None, None))
            con.execute("UPDATE report_original SET relative_path=?, size_bytes=? WHERE sha256=?",
                        (path, size, digest))
            found += path is not None
    if con.execute("PRAGMA foreign_key_check(report_page)").fetchone() or con.execute("""
        SELECT 1 FROM report_page GROUP BY sha256, parser_id, parser_version
        HAVING MIN(page_number)!=1 OR MAX(page_number)!=COUNT(*)
           OR MIN(page_count)!=COUNT(*) OR MAX(page_count)!=COUNT(*)
    """).fetchone():
        raise ValueError("副本页版本不完整或原件关联失效")
    con.execute("CREATE TABLE IF NOT EXISTS sync_log(name TEXT PRIMARY KEY, last_at TEXT)")
    ensure_scan_columns(con)
    if old_window is not None:
        con.execute("""INSERT INTO sync_log(name, pending_from) VALUES ('report_original', ?)
                    ON CONFLICT(name) DO UPDATE SET pending_from=excluded.pending_from
                    WHERE scanned_through IS NULL AND pending_from IS NULL""", (old_window,))
        boundary = con.execute("""SELECT COALESCE(scanned_through,pending_from)
                               FROM sync_log WHERE name='report_original'""").fetchone()[0]
        if boundary < old_window:
            raise ValueError("新旧采集进度冲突，须保留双方记录核对")
    con.execute("DELETE FROM sync_log WHERE name IN ('report_source','report_parse','report_page','report_sync')")
    for table in _RETIRED:
        con.execute(f"DROP TABLE IF EXISTS {table}")
    update_report_metadata(con)
    con.executemany("DELETE FROM metadata WHERE name=?", [(table,) for table in _RETIRED])
    return {"originals": total, "available": found, "pending": total - found,
            "legacy_converted": legacy, "old_window": old_window}


def migrate(source: Path, destination: Path, corpus: Path | None = None) -> dict:
    """Create a new backup and migrate it, keeping the source for recovery."""
    if not source.is_file():
        raise FileNotFoundError(source)
    if corpus is not None and not corpus.is_dir():
        raise FileNotFoundError(corpus)
    destination.touch(exist_ok=False)
    target_directory = destination.parent / "data" / f"{destination.stem}-pdfs"
    with connection(source, readonly=True) as old, closing(sqlite3.connect(destination)) as copy:
        old.backup(copy)
        has_reports = copy.execute("SELECT 1 FROM sqlite_master WHERE name='report_original'").fetchone()
        needed = ({row[0] for row in copy.execute("SELECT sha256 FROM report_original")}
                  if has_reports else set())
        recovered = {}
        roots = [original_directory(source)]
        if corpus is not None:
            roots.insert(0, corpus)
        for root in roots:
            for path in root.rglob("*.pdf"):
                if len(recovered) == len(needed):
                    break
                with path.open("rb") as file:
                    content = file.read(MAX_PDF_BYTES + 1)
                if not content.startswith(b"%PDF-") or len(content) > MAX_PDF_BYTES:
                    continue
                digest = sha256(content).hexdigest()
                if digest in needed and digest not in recovered:
                    name = f"{digest}.pdf"
                    publish_pdf(target_directory, name, content)
                    recovered[digest] = name, len(content)
        copy.execute("BEGIN IMMEDIATE")
        try:
            result = convert_copy(copy, recovered)
            copy.commit()
        except Exception:
            copy.rollback()
            raise
    return {**result, "original_directory": str(target_directory)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--source", type=Path, required=True)
    ap.add_argument("--copy", type=Path, required=True)
    ap.add_argument("--pdf-root", type=Path)
    args = ap.parse_args()
    try:
        print(json.dumps(migrate(args.source, args.copy, args.pdf_root), ensure_ascii=False))
    except (ValueError, OSError, sqlite3.Error) as exc:
        ap.exit(1, f"研报副本迁移失败：{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
