"""SQLite analysis history, exact-key lookup, and explicit legacy migration."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3

_OLD = ("run_id", "sha256", "parser_id", "parser_version", "payload_sha256", "model",
        "config_sha256", "status", "created_at", "record")
_NEW = ("report_id", "index_id", "task", "task_version", "output_version", "input_sha256")
_DDL = """CREATE TABLE IF NOT EXISTS report_analysis(
    run_id TEXT PRIMARY KEY, sha256 TEXT, parser_id TEXT, parser_version TEXT,
    payload_sha256 TEXT, model TEXT, config_sha256 TEXT NOT NULL, status TEXT NOT NULL,
    created_at TEXT NOT NULL, record TEXT NOT NULL,
    report_id TEXT, index_id INTEGER, task TEXT NOT NULL, task_version TEXT NOT NULL,
    output_version TEXT NOT NULL, input_sha256 TEXT
)"""
_LOOKUP = """CREATE INDEX IF NOT EXISTS analysis_task_lookup ON report_analysis
    (report_id,task,task_version,output_version,input_sha256,config_sha256,status,created_at)"""


def _ro(db: Path):
    return sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)


def _columns(con):
    return tuple(row[1] for row in con.execute("PRAGMA table_info(report_analysis)"))


def _ensure(con):
    before = _columns(con)
    if before == _OLD:
        raise ValueError("legacy analysis schema: explicitly migrate an isolated copy before writing")
    if before and before != _OLD + _NEW:
        raise ValueError("unrecognized analysis schema")
    con.execute(_DDL)
    con.execute(_LOOKUP)


def migrate(db: Path):
    """Upgrade an explicitly supplied isolated database, preserving legacy row bytes."""
    if not db.is_file():
        raise ValueError("an existing isolated copy is required")
    with closing(sqlite3.connect(db, timeout=30)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        before = _columns(con)
        if before != _OLD:
            _ensure(con)
            return 0
        con.execute("ALTER TABLE report_analysis RENAME TO report_analysis_old")
        _ensure(con)
        cols = ",".join(_OLD)
        con.execute(
            f"""INSERT INTO report_analysis ({cols},task,task_version,output_version)
                SELECT {cols},'legacy_full','research-reading-3','legacy/3' FROM report_analysis_old"""
        )
        changed = con.execute("SELECT changes()").fetchone()[0]
        for left, right in (("report_analysis_old", "report_analysis"), ("report_analysis", "report_analysis_old")):
            if con.execute(
                f"SELECT {cols} FROM {left} EXCEPT SELECT {cols} FROM {right} LIMIT 1"
            ).fetchone():
                raise ValueError("legacy migration verification failed")
        con.execute("DROP TABLE report_analysis_old")
        return changed


def reusable(db: Path, *, report_id, task, task_version, output_version, input_sha256, config_sha256):
    if not db.is_file():
        return None
    with closing(_ro(db)) as con:
        if _columns(con) != _OLD + _NEW:
            return None
        entry = con.execute(
            """SELECT record FROM report_analysis WHERE report_id=? AND task=? AND task_version=?
               AND output_version=? AND input_sha256=? AND config_sha256=? AND status='complete'
               AND COALESCE(json_extract(record,'$.reuse_allowed'),1)=1
               ORDER BY created_at DESC,rowid DESC LIMIT 1""",
            (report_id, task, task_version, output_version, input_sha256, config_sha256),
        ).fetchone()
    return json.loads(entry[0]) if entry else None


def append(db: Path, record):
    identity = record.get("identity") or {}
    values = (
        record["run_id"], record.get("sha256"), identity.get("parser_id"),
        identity.get("parser_version"), identity.get("payload_sha256"), record.get("model"),
        record["config_sha256"], record["status"], json.dumps(record, ensure_ascii=False, allow_nan=False),
        *[record.get(k) for k in _NEW],
    )
    with closing(sqlite3.connect(db, timeout=30)) as con, con:
        con.execute("BEGIN IMMEDIATE")
        _ensure(con)
        con.execute(
            """INSERT INTO report_analysis
               (run_id,sha256,parser_id,parser_version,payload_sha256,model,config_sha256,status,record,
                report_id,index_id,task,task_version,output_version,input_sha256,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))""",
            values,
        )


def validate_writable_schema(db: Path):
    """Fail before evidence work or model calls if an explicit migration is needed."""
    if not db.is_file():
        return
    with closing(_ro(db)) as con:
        before = _columns(con)
    if before == _OLD:
        raise ValueError("legacy analysis schema: explicitly migrate an isolated copy before writing")
    if before and before != _OLD + _NEW:
        raise ValueError("unrecognized analysis schema")


def listing(db: Path, *, phase=None):
    if not db.is_file():
        return []
    with closing(_ro(db)) as con:
        if not _columns(con):
            return []
        rows = [json.loads(row[0]) for row in con.execute(
            "SELECT record FROM report_analysis ORDER BY created_at,rowid"
        )]
    return [row for row in rows if phase is None or row.get("labels", {}).get("phase", row["config"].get("phase")) == phase]
