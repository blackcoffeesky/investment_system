"""Versioned PDF pages and legacy copy verification."""
from contextlib import closing
from itertools import groupby
import os
from pathlib import Path
import sqlite3

from datahub.port import DataPort
from text_analysis.pdf_text import PARSER_ID, PARSER_VERSION, parse_pdf

DDL = """CREATE TABLE IF NOT EXISTS report_page (
    sha256 TEXT NOT NULL, parser_id TEXT NOT NULL, parser_version TEXT NOT NULL,
    page_number INTEGER NOT NULL CHECK(page_number > 0),
    text TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('text','no_text')),
    page_count INTEGER NOT NULL CHECK(page_count >= page_number),
    PRIMARY KEY (sha256, parser_id, parser_version, page_number)
)"""
COLUMNS = "sha256, parser_id, parser_version, page_number, text, status, page_count"


class ReportPages:
    def __init__(self, originals: DataPort, db: Path | None = None):
        self.originals = originals
        self.db = (db or Path(os.environ.get("TEXT_ANALYSIS_DB") or
                              Path(__file__).with_name("text_analysis.sqlite"))).resolve()
        self.original_db = Path(originals.db_path).resolve()
        if self.db == self.original_db or (
            self.db.exists() and self.original_db.exists() and self.db.samefile(self.original_db)
        ):
            raise ValueError("页库和原件库必须独立")

    def _connect(self):
        self.db.parent.mkdir(parents=True, exist_ok=True)
        return closing(sqlite3.connect(self.db, timeout=30))

    def _insert(self, con, rows):
        if not rows:
            raise ValueError("解析版本没有页面")
        key = rows[0][:3]
        count = len(rows)
        if any(row[:3] != key or row[3] != index or row[6] != count
               for index, row in enumerate(rows, 1)):
            raise ValueError(f"解析版本页集合不完整：{key}")
        previous = con.execute(f"""SELECT {COLUMNS} FROM report_page
            WHERE sha256=? AND parser_id=? AND parser_version=? ORDER BY page_number""", key).fetchall()
        if previous:
            if previous != rows:
                raise ValueError(f"已存在解析版本内容冲突：{key}")
            return 0
        con.executemany("INSERT INTO report_page VALUES (?,?,?,?,?,?,?)", rows)
        return count

    def parse(self, digest: str) -> int:
        document = parse_pdf(self.originals.read_report_file(digest))
        if document.status != "complete":
            errors = [f"page {p.page_number}: {p.error}" for p in document.pages if p.status == "failed"]
            raise ValueError(f"{document.status}: {document.error or ', '.join(errors)}")
        if document.sha256 != digest:
            raise ValueError("解析原件 SHA-256 不一致")
        rows = [(digest, document.parser_id, document.parser_version, p.page_number,
                 p.text, p.status, document.page_count) for p in document.pages]
        with self._connect() as con, con:
            con.execute("BEGIN IMMEDIATE")
            con.execute(DDL)
            return self._insert(con, rows)

    def query(self, digest, *, parser_id=None, parser_version=None, page=None) -> list[dict]:
        if page is not None and page < 1:
            raise ValueError("物理页码从 1 开始")
        if not self.db.is_file():
            return []
        with closing(sqlite3.connect(self.db.as_uri()+"?mode=ro", uri=True)) as con:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE name='report_page'").fetchone():
                return []
            rows = con.execute(f"""SELECT {COLUMNS} FROM report_page
                WHERE sha256=? AND (? IS NULL OR parser_id=?) AND (? IS NULL OR parser_version=?)
                ORDER BY parser_id,parser_version,page_number""",
                (digest, parser_id, parser_id, parser_version, parser_version)).fetchall()
        results = []
        for (_, parser, version), group in groupby(rows, key=lambda row: row[:3]):
            items = list(group)
            count = len(items)
            if any(row[3] != i or row[6] != count for i, row in enumerate(items, 1)):
                continue
            results.append({"parser_id": parser, "parser_version": version, "page_count": count,
                            "pages": [{"page_number": row[3], "text": row[4], "status": row[5]}
                                      for row in items if page is None or row[3] == page]})
        return results

    def pending(self, limit: int) -> list[str]:
        if limit < 1:
            raise ValueError("limit 须为正整数")
        complete = set()
        if self.db.is_file():
            with closing(sqlite3.connect(self.db.as_uri()+"?mode=ro", uri=True)) as con:
                if con.execute("SELECT 1 FROM sqlite_master WHERE name='report_page'").fetchone():
                    complete = {row[0] for row in con.execute("""SELECT sha256 FROM report_page
                        WHERE parser_id=? AND parser_version=? GROUP BY sha256
                        HAVING MIN(page_number)=1 AND MAX(page_number)=COUNT(*)
                           AND MIN(page_count)=COUNT(*) AND MAX(page_count)=COUNT(*)""",
                        (PARSER_ID, PARSER_VERSION))}
        return [row["sha256"] for row in self.originals.list_report_originals()
                if row["relative_path"] is not None and row["sha256"] not in complete][:limit]

    def migrate_legacy(self, *, drop: bool = False) -> int:
        """Copy and verify complete versions before optionally retiring the source table."""
        with closing(sqlite3.connect(self.original_db.as_uri()+"?mode=rw", uri=True, timeout=30)) as source, source:
            source.execute("BEGIN IMMEDIATE")
            if not source.execute("SELECT 1 FROM sqlite_master WHERE name='report_page'").fetchone():
                return 0
            known = {row["sha256"] for row in self.originals.list_report_originals()}
            with self._connect() as target, target:
                target.execute("BEGIN IMMEDIATE")
                target.execute(DDL)
                copied = 0
                rows = source.execute(f"SELECT {COLUMNS} FROM report_page ORDER BY sha256,parser_id,parser_version,page_number")
                for (digest, _, _), group in groupby(rows, key=lambda row: row[:3]):
                    if digest not in known:
                        raise ValueError(f"研报原件未登记：{digest}")
                    copied += self._insert(target, list(group))
            if drop:
                source.execute("DROP TABLE report_page")
                source.execute("DELETE FROM metadata WHERE name='report_page'")
            return copied
