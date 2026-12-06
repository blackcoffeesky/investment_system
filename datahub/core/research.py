"""SQLite storage for complete research PDF extractions and their origins."""

from dataclasses import dataclass
from pathlib import Path
import sqlite3

import pandas as pd

from datahub.core.conn import connection


@dataclass(frozen=True)
class ReportSource:
    source: str
    info_code: str
    title: str
    org: str
    date: str
    url: str


_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS report_original (
        sha256 TEXT PRIMARY KEY NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS report_source (
        sha256 TEXT NOT NULL REFERENCES report_original(sha256),
        source TEXT NOT NULL, info_code TEXT NOT NULL, title TEXT NOT NULL,
        org TEXT NOT NULL, date TEXT NOT NULL, url TEXT NOT NULL,
        PRIMARY KEY (sha256, source, info_code)
    )""",
    """CREATE TABLE IF NOT EXISTS report_parse (
        sha256 TEXT NOT NULL REFERENCES report_original(sha256),
        parser_id TEXT NOT NULL, parser_version TEXT NOT NULL,
        page_count INTEGER NOT NULL CHECK (page_count > 0),
        PRIMARY KEY (sha256, parser_id, parser_version)
    )""",
    """CREATE TABLE IF NOT EXISTS report_page (
        sha256 TEXT NOT NULL, parser_id TEXT NOT NULL, parser_version TEXT NOT NULL,
        page_number INTEGER NOT NULL CHECK (page_number > 0),
        text TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('text','no_text')),
        PRIMARY KEY (sha256, parser_id, parser_version, page_number),
        FOREIGN KEY (sha256, parser_id, parser_version)
            REFERENCES report_parse(sha256, parser_id, parser_version)
    )""",
)


TABLES = ("report_original", "report_source", "report_parse", "report_page")
_VERSION_KEY = ("sha256", "parser_id", "parser_version")
_COLUMNS = {
    "report_original": ("sha256",),
    "report_source": ("sha256", "source", "info_code", "title", "org", "date", "url"),
    "report_parse": (*_VERSION_KEY, "page_count"),
    "report_page": (*_VERSION_KEY, "page_number", "text", "status"),
}
_KEYS = {
    "report_original": ("sha256",),
    "report_source": ("sha256", "source", "info_code"),
    "report_parse": _VERSION_KEY,
}


def differences(con: sqlite3.Connection | None,
                frames: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    if con is None:
        return frames
    existing = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    changes = frames.copy()
    for table, keys in _KEYS.items():
        frame = frames[table]
        if frame.empty or table not in existing:
            continue
        row = tuple(frame.iloc[0][key] for key in keys)
        where = " AND ".join(f"{key}=?" for key in keys)
        columns = _COLUMNS[table]
        previous = con.execute(f"SELECT {', '.join(columns)} FROM {table} WHERE {where}", row).fetchone()
        if previous is not None and (
            table != "report_source" or tuple(previous) == tuple(frame.iloc[0])
        ):
            changes[table] = frame.iloc[:0]
    if changes["report_parse"].empty:
        changes["report_page"] = frames["report_page"].iloc[:0]
    return changes


def write_reports(con: sqlite3.Connection, changes: dict[str, pd.DataFrame]) -> dict[str, int]:
    """Write related rows in foreign-key order within the caller's transaction."""
    for statement in _SCHEMA:
        con.execute(statement)
    counts = {}
    for table, columns in _COLUMNS.items():
        frame = changes[table]
        if frame.empty:
            continue
        placeholders = ", ".join("?" for _ in columns)
        sql = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})"
        if table == "report_source":
            sql += """ ON CONFLICT (sha256, source, info_code) DO UPDATE SET
                       title=excluded.title, org=excluded.org, date=excluded.date, url=excluded.url"""
        counts[table] = con.executemany(sql, frame[list(columns)].itertuples(index=False, name=None)).rowcount
    return counts


def query_report(db: Path, sha256: str, *, parser_id: str | None = None,
                 parser_version: str | None = None, page: int | None = None) -> dict | None:
    """Read an original and committed versions in a single SQLite snapshot."""
    if page is not None and page < 1:
        raise ValueError("page numbers start at 1")
    if not db.is_file():
        return None
    with connection(db, readonly=True) as con:
        con.execute("BEGIN")
        if con.execute("SELECT name FROM sqlite_master WHERE name='report_original'").fetchone() is None:
            return None
        if con.execute("SELECT 1 FROM report_original WHERE sha256=?", (sha256,)).fetchone() is None:
            return None
        sources = con.execute(
            """SELECT source, info_code, title, org, date, url FROM report_source
               WHERE sha256=? ORDER BY source, info_code""", (sha256,))
        versions = con.execute(
            """SELECT parser_id, parser_version, page_count FROM report_parse WHERE sha256=?
               AND (? IS NULL OR parser_id=?) AND (? IS NULL OR parser_version=?)
               ORDER BY parser_id, parser_version""",
            (sha256, parser_id, parser_id, parser_version, parser_version),
        )
        results = []
        for version in versions:
            pages = con.execute(
                """SELECT page_number, text, status FROM report_page
                   WHERE sha256=? AND parser_id=? AND parser_version=?
                   AND (? IS NULL OR page_number=?) ORDER BY page_number""",
                (sha256, version["parser_id"], version["parser_version"], page, page),
            )
            results.append({**dict(version), "pages": [dict(row) for row in pages]})
        return {"sha256": sha256, "sources": [dict(row) for row in sources], "results": results}
