"""业务表 metadata 的初始化和覆盖范围刷新。"""

from __future__ import annotations

import sqlite3

from datahub.core.schema import EAV_TABLES, REPORT_INTERNAL_TABLES, legacy_reports, migrate_data_tables, migrate_metadata
from datahub.core.read import LONG_SCHEMAS, STATIC_SCHEMAS

INFRA_TABLES = ("metadata", "missing", "sync_log", "sqlite_sequence", *REPORT_INTERNAL_TABLES)

# 自动建表时的元信息提示（不写的话会按日频猜测，过期判断会误报）
FREQ_HINT = {
    "stock_daily": ("D", "CN", 0),
    "retail_sales_mom": ("M", "NONE", 15),
    "world_tension": ("D", "US", 0),
    # lag 20：WGC 月报 10 月数据 11-16 就能拿到；
    # 40 天时"对齐日"和"新鲜度宽限"双双过晚，且月频 lag≥周期会让 overdue 永不可达。
    "gold_etf_holdings": ("M", "NONE", 20),
    "cb_holdings": ("Q", "NONE", 45),
    # 美联储 H.10 周报：汇率与广义美元指数按周发布，落后 7~10 天是常态
    "usdcny": ("D", "US", 8),
    "usd_index": ("D", "US", 8),
    "fed_rate": ("D", "US", 2),
    "real_yield_10y": ("D", "US", 2),
    "vix": ("D", "US", 2),
    # 成交额/换手率都是 A 股日频，必须挂 SSE 日历，
    # 否则会把周末当成缺口（历史缺口 1840 天就是这么来的）
    "csi_all": ("D", "CN", 0),
    # 公司三表：低频 + 事件型
    "company": ("M", "CN", 0),          # 静态档案，每月刷
    # 股本变动是**事件表**（一股本一年可能好几笔，也可能没有）：不能按"每季一行"
    # 判缺口，否则 `check` 会报"同季多行 141 期"（那是正常的）。SPARSE = 只要求
    # "别太久没更新"（`find_gaps` 的 stale，>90 天）。
    "shares_history": ("SPARSE", "CN", 0),   # 股本快照，季度刷
}


MONEY_TABLES = ("m1_yoy", "m2_yoy", "m1_level", "m2_level")


def ensure_metadata(con: sqlite3.Connection, *, commit: bool = True) -> int:
    """给"有表但没有 metadata 行"的表补一条最小元数据。

    顺手两件事：老库补列（`migrate_metadata`）、把误登进 metadata 的基础设施表清掉。
    后者是自愈：上一次的 bug 把 `sync_log` 登记成了一张数据表，光改排除名单不够，
    已经落库的那一行得删掉，否则 `fin.tables()` / `check` 会一直带着它。
    """
    migrate_metadata(con, commit=False)
    migrate_data_tables(con, commit=False)
    ph = ",".join("?" * len(INFRA_TABLES))
    con.execute(f"DELETE FROM metadata WHERE name IN ({ph})", INFRA_TABLES)

    have = {r[0] for r in con.execute("SELECT name FROM metadata")}
    names = [r[0] for r in con.execute(
        f"SELECT name FROM sqlite_master WHERE type='table'"
        f" AND name NOT IN ({ph})"
        f" AND name NOT LIKE 'ops_%' AND name NOT LIKE 'sqlite_%'", INFRA_TABLES)]
    # 先纠正**已有表**的 market / lag：发布滞后和市场归属会变，
    # 但这段逻辑以前只在新表分支里跑，老表永远修不到（周末被当缺口的根因）。
    # 登记为 EAV 的表：老库可能已被猜成 multi → 就地纠正（幂等）
    for name in EAV_TABLES:
        con.execute("UPDATE metadata SET kind='eav' WHERE name=? AND kind!='eav'", (name,))

    for name, (freq, market, lag) in FREQ_HINT.items():
        if name in have:
            con.execute("UPDATE metadata SET lag_days=?, market=?, freq=?"
                        " WHERE name=?", (lag, market, freq, name))

    n = 0
    for name in names:
        if name in REPORT_KINDS:
            continue
        if name in have:
            continue
        cols = [r[1] for r in con.execute(f'PRAGMA table_info("{name}")')]
        if name in EAV_TABLES:
            kind = "eav"
        elif name in LONG_SCHEMAS:
            kind = "long"
        elif name in STATIC_SCHEMAS:
            kind = "static"
        elif cols == ["date", "value"]:
            kind = "single"
        else:
            kind = "multi"
        freq, market, lag = FREQ_HINT.get(
            name, ("M", "NONE", 12) if name in MONEY_TABLES else ("D", "NONE", 0)
        )
        con.execute(
            "INSERT OR IGNORE INTO metadata(name, display, freq, unit, start_date,"
            " end_date, n_rows, note, kind, columns, market, lag_days)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (name, name, freq, "", "", "", 0, "自动创建", kind,
             ",".join(c for c in cols if c != "date"), market, lag))
        n += 1
    update_report_metadata(con)
    if commit:
        con.commit()
    return n


def refresh_metadata(con: sqlite3.Connection, *, commit: bool = True) -> int:
    """按实际表内容重写 metadata 的起止日期与行数。

    `static` 表（如 `company`）没有日期轴：只统计行数，起止日期留空。
    以前统一跑 `MIN(date)`，static 表会抛 OperationalError 被静默跳过，
    于是 `company` 的 `n_rows` 永远停在 0。
    """
    n = 0
    for name, _kind in con.execute("SELECT name, kind FROM metadata").fetchall():
        if name in REPORT_KINDS:
            continue
        cols = [r[1] for r in con.execute(f'PRAGMA table_info("{name}")')]
        if not cols:
            continue
        try:
            if "date" in cols:
                cur = con.execute(
                    f'SELECT MIN(date), MAX(date), COUNT(*) FROM "{name}"').fetchone()
                if not cur or cur[2] == 0:
                    continue
                con.execute(
                    "UPDATE metadata SET start_date=?, end_date=?, n_rows=? WHERE name=?",
                    (cur[0], cur[1], int(cur[2]), name))
            else:
                cur = con.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()
                if not cur or cur[0] == 0:
                    continue
                con.execute("UPDATE metadata SET n_rows=? WHERE name=?",
                            (int(cur[0]), name))
        except sqlite3.OperationalError:
            continue
        n += 1
    if commit:
        con.commit()
    return n


REPORT_KINDS = {"report_original": ("文档原件", "document", "PDF"),
                "report_page": ("文档页面", "document_page", "页")}


def update_report_metadata(con: sqlite3.Connection) -> None:
    """Refresh counts and publication bounds without loading page text."""
    if legacy_reports(con) or not con.execute(
        "SELECT 1 FROM sqlite_master WHERE name='report_original'"
    ).fetchone():
        return
    from datahub.core.schema import METADATA_DDL, REPORT_COLUMNS

    con.execute(METADATA_DDL)
    for name, (display, kind, unit) in REPORT_KINDS.items():
        relation = ("report_original o" if name == "report_original"
                    else "report_page p LEFT JOIN report_original o USING(sha256)")
        first, last, count = con.execute(
            f"SELECT MIN(o.published_date), MAX(o.published_date), COUNT(*) FROM {relation}"
        ).fetchone()
        con.execute("""
            INSERT INTO metadata(name, display, kind, freq, market, unit, columns, start_date, end_date, n_rows, note)
            VALUES (?, ?, ?, 'SPARSE', 'NONE', ?, ?, ?, ?, ?, '日期覆盖按原件发布日期')
            ON CONFLICT(name) DO UPDATE SET kind=excluded.kind, freq=excluded.freq,
            columns=excluded.columns, start_date=excluded.start_date, end_date=excluded.end_date,
            n_rows=excluded.n_rows, note=excluded.note
        """, (name, display, kind, unit, ",".join(REPORT_COLUMNS[name]), first, last, count))
