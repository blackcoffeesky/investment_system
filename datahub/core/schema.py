"""SQLite 表结构。两个命名空间分开定义。

- `DATA_DDL`：金融数据（metadata / missing / 各序列表）
- `METADATA_MIGRATIONS` / `migrate_metadata`：老库补列 + 空串日期转 NULL（改表也只能有这一处）

它们共用一个 sqlite 文件（为了"状态 + 消息"的单事务原子写），但**语义隔离**：
`fin.tables()` 只认 metadata 里登记过的表，ops_* 永不进 metadata。
"""

from __future__ import annotations

import json
import sqlite3

# ---------------------------------------------------------------- 金融数据
#: **非标准形态的表在这里登记**，不要靠列名猜。
#: 猜错过：`finances` 是 EAV（`thscode, report, abilities, index_id, value`），
#: 因为列不等于 `["date","value"]` 被当成 `multi`，于是 `check` 去 `read` 它 →
#: `DatabaseError` → **整条 validate 流水线被 block**，所以必须显式登记。
#:
#: 加新表时：形态不是 single/multi/long/static 的，**先在这里登记**，
#: 否则默认路径一定假设它可 `read`。
EAV_TABLES: dict[str, dict[str, object]] = {
    "finances": {
        "pk": ("thscode", "report", "abilities", "index_id"),
        "entity": "thscode",     # 覆盖度：有多少只
        "period": "report",      # 覆盖度/新鲜度：报表期（"2026-3"）
    },
}

# 老库补列（新库由 DATA_DDL 直接建好）。
# `source` / `depends` 不在 metadata 里（派生量不落表、不进 metadata），只在 `METADATA_DROPS`；
# 见 `METADATA_DROPS`。这里不再新增列。
METADATA_MIGRATIONS: dict[str, str] = {}

#: 要从老库里**删掉**的 metadata 列（幂等：列不在就跳过）。
#: SQLite 3.35+ 支持 `ALTER TABLE ... DROP COLUMN`（本机 3.53）。
METADATA_DROPS: tuple[str, ...] = ("source", "depends")


MISSING_DDL = """
CREATE TABLE IF NOT EXISTS missing (
    name      TEXT NOT NULL,
    date      TEXT NOT NULL,
    reason    TEXT,
    noted_at  TEXT,
    PRIMARY KEY (name, date)
);
"""

METADATA_DDL = """
CREATE TABLE IF NOT EXISTS metadata (
    name        TEXT PRIMARY KEY,
    display     TEXT,
    freq        TEXT,
    unit        TEXT,
    start_date  TEXT,
    end_date    TEXT,
    n_rows      INTEGER,
    note        TEXT,
    kind        TEXT DEFAULT 'single',
    columns     TEXT,
    market      TEXT DEFAULT 'CN',    -- CN / US / NONE：判断"哪些日子本该有数据"
    lag_days    INTEGER DEFAULT 0     -- 公布滞后天数：数据期结束后多少天才可见
    -- 派生量**不进** metadata（不落表、没有 sync_log）；依赖写在 `fin/derive.DERIVED` 的
    -- depends / depends_note 里。
);
"""

SYNC_LOG_DDL = """
-- 上次成功抓取时间：事件型表（分红/股本）没有"当期"概念，只能按时间间隔节流
CREATE TABLE IF NOT EXISTS sync_log (
    name     TEXT PRIMARY KEY,
    last_at  TEXT
);

"""

FINANCES_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS finances (
    thscode    TEXT    NOT NULL,
    report     TEXT    NOT NULL,
    abilities  TEXT    NOT NULL,
    index_id   TEXT    NOT NULL,
    value      TEXT    DEFAULT NULL,
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (thscode, report, abilities, index_id)
);""",
    """CREATE INDEX IF NOT EXISTS idx_finances_stock_report ON finances (thscode, report);""",
    """CREATE INDEX IF NOT EXISTS idx_finances_ability_index ON finances (abilities, index_id);""",
)

DATA_SCHEMA_STATEMENTS = (METADATA_DDL, SYNC_LOG_DDL, MISSING_DDL, *FINANCES_SCHEMA_STATEMENTS)
DATA_DDL = "\n".join(DATA_SCHEMA_STATEMENTS)

SERIES_DDL = """
CREATE TABLE IF NOT EXISTS "{name}" (
    date  TEXT PRIMARY KEY,
    value REAL
);
"""


# 数据表补列（列定义在 `fin/read.py` 的 LONG_SCHEMAS，这里只放"给老库补"的 DDL）
DATA_MIGRATIONS: dict[str, dict[str, str]] = {
    # dividend 已并入 adj_factor，这里只借它这两列（其余列 adj_factor 本来就有）
    "adj_factor": {
        "report_end": "ALTER TABLE adj_factor ADD COLUMN report_end TEXT",
        "plan": "ALTER TABLE adj_factor ADD COLUMN plan TEXT",
    },
}


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    return bool(con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _add_columns(con: sqlite3.Connection, table: str, wanted: dict[str, str]) -> list[str]:
    """给已存在的表补缺列（幂等）。表还不存在就跳过——建表由 DATA_DDL / LONG_SCHEMAS 负责。"""
    if not _table_exists(con, table):
        return []
    have = {r[1] for r in con.execute(f'PRAGMA table_info("{table}")')}
    done = []
    for col, ddl in wanted.items():
        if col not in have:
            con.execute(ddl)
            done.append(f"{table}.{col}")
    return done


def _drop_columns(con: sqlite3.Connection, table: str,
                  unwanted: tuple[str, ...]) -> list[str]:
    """从已存在的表里删掉废弃列（幂等：列不在就跳过）。

    SQLite 3.35+ 才支持 `ALTER TABLE ... DROP COLUMN`；更低版本只能整表重建，
    这里直接报错而不是静默跳过——否则老库会带着废弃列一直跑，谁也发现不了。
    """
    if not _table_exists(con, table):
        return []
    have = {r[1] for r in con.execute(f'PRAGMA table_info("{table}")')}
    done = []
    for col in unwanted:
        if col in have:
            con.execute(f'ALTER TABLE "{table}" DROP COLUMN "{col}"')
            done.append(f"drop {table}.{col}")
    return done


def migrate_metadata(con: sqlite3.Connection, *, commit: bool = True) -> list[str]:
    """给已有库补 metadata 的新列、删掉废弃列、并把空串日期统一成 NULL。幂等。

    为什么空串要转 NULL：`''` 会让下游的 `isna()` 漏过去（static 表的
    start_date/end_date 就是空串），排序时 `''` 又会排在最前，都是暗坑。

    返回这次做了哪些改动，供调用方打日志。
    """
    if not _table_exists(con, "metadata"):
        return []                     # 全新的库：DATA_DDL 会直接建好，不用迁移
    done = _add_columns(con, "metadata", METADATA_MIGRATIONS)
    done += _drop_columns(con, "metadata", METADATA_DROPS)
    for col in ("start_date", "end_date"):
        cur = con.execute(f"UPDATE metadata SET {col}=NULL WHERE {col}=''")
        if cur.rowcount:
            done.append(f"{col}: '' → NULL（{cur.rowcount} 行）")
    if done and commit:
        con.commit()
    return done


def migrate_data_tables(con: sqlite3.Connection, *, commit: bool = True) -> list[str]:
    """给已有的**数据表**补列（`DATA_MIGRATIONS`）。幂等。"""
    done: list[str] = []
    for table, wanted in DATA_MIGRATIONS.items():
        done += _add_columns(con, table, wanted)
    if done and commit:
        con.commit()
    return done


INDEX_DDL = 'CREATE INDEX IF NOT EXISTS "idx_{name}_date" ON "{name}"(date);'


REPORT_SCHEMA_STATEMENTS = (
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


_REPORT_VERSION_KEY = ("sha256", "parser_id", "parser_version")
REPORT_COLUMNS = {
    "report_original": ("sha256", "relative_path", "size_bytes", "published_date", "origins"),
    "report_page": (*_REPORT_VERSION_KEY, "page_number", "text", "status", "page_count"),
}
REPORT_TABLES = tuple(REPORT_COLUMNS)
REPORT_INTERNAL_TABLES = ("report_source", "report_parse", "report_sync")
REPORT_FILE_DDL = (
    """CREATE TABLE IF NOT EXISTS report_original (
        sha256 TEXT PRIMARY KEY NOT NULL,
        relative_path TEXT, size_bytes INTEGER, published_date TEXT,
        origins TEXT NOT NULL,
        CHECK ((relative_path IS NULL AND size_bytes IS NULL)
            OR (relative_path IS NOT NULL AND size_bytes > 0))
    )""",
    """CREATE TABLE IF NOT EXISTS report_page (
        sha256 TEXT NOT NULL REFERENCES report_original(sha256),
        parser_id TEXT NOT NULL, parser_version TEXT NOT NULL,
        page_number INTEGER NOT NULL CHECK (page_number > 0),
        text TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('text','no_text')),
        page_count INTEGER NOT NULL CHECK (page_count >= page_number),
        PRIMARY KEY (sha256, parser_id, parser_version, page_number)
    )""",
)


def legacy_reports(con: sqlite3.Connection) -> bool:
    columns = {row[1] for row in con.execute("PRAGMA table_info(report_original)")}
    return bool(columns and "relative_path" not in columns)


REPORT_SYNC_DDL = """CREATE TABLE IF NOT EXISTS report_sync (
    source_id TEXT PRIMARY KEY NOT NULL,
    window_start TEXT NOT NULL
)"""


def migrate_report_copy(con: sqlite3.Connection, files: dict[str, tuple[str, int]]) -> tuple[int, int]:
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
    for table in ("legacy_report_page", "report_parse", "report_source", "legacy_report_original"):
        con.execute(f"DROP TABLE {table}")
    return total, found


def ensure_scan_columns(con: sqlite3.Connection) -> None:
    columns = {row[1] for row in con.execute("PRAGMA table_info(sync_log)")}
    for name in ("scanned_through", "pending_from"):
        if name not in columns:
            con.execute(f"ALTER TABLE sync_log ADD COLUMN {name} TEXT")


def scan_boundary(con: sqlite3.Connection, key: str, source_id: str) -> str | None:
    columns = {row[1] for row in con.execute("PRAGMA table_info(sync_log)")}
    if {"scanned_through", "pending_from"} <= columns:
        row = con.execute("SELECT COALESCE(scanned_through, pending_from) FROM sync_log WHERE name=?",
                          (key,)).fetchone()
        if row and row[0]:
            return row[0]
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='report_sync'").fetchone():
        row = con.execute("SELECT window_start FROM report_sync WHERE source_id=?", (source_id,)).fetchone()
        return row[0] if row else None
    return None
