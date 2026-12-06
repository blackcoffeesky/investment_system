"""SQLite storage for complete research PDF extractions and their origins."""

from dataclasses import dataclass
from pathlib import Path

from datahub.core.conn import connection, transaction
from datahub.parsers.pdf_text import DocumentText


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


def store_report(db: Path, result: DocumentText, source: ReportSource) -> bool:
    """Commit one complete extraction and its source together. Return whether it was new."""
    if (result.status != "complete" or result.sha256 is None or result.page_count is None
            or result.page_count < 1
            or [page.page_number for page in result.pages] != list(range(1, result.page_count + 1))
            or any(page.status not in ("text", "no_text") for page in result.pages)):
        raise ValueError("only complete, consecutively numbered extractions can be stored")
    key = (result.sha256, result.parser_id, result.parser_version)
    with transaction(db) as con:
        for statement in _SCHEMA:
            con.execute(statement)
        con.execute("INSERT INTO report_original VALUES (?) ON CONFLICT DO NOTHING", key[:1])
        con.execute(
            """INSERT INTO report_source VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (sha256, source, info_code) DO UPDATE SET
               title=excluded.title, org=excluded.org, date=excluded.date, url=excluded.url""",
            (result.sha256, source.source, source.info_code, source.title, source.org, source.date, source.url),
        )
        inserted = con.execute(
            "INSERT INTO report_parse VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (*key, result.page_count),
        ).rowcount == 1
        if inserted:
            con.executemany(
                "INSERT INTO report_page VALUES (?, ?, ?, ?, ?, ?)",
                ((*key, page.page_number, page.text, page.status) for page in result.pages),
            )
    return inserted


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
