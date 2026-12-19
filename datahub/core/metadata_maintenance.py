"""业务表 metadata 的初始化和覆盖范围刷新。"""

from __future__ import annotations

import sqlite3

from datahub.core.schema import EAV_TABLES, migrate_data_tables, migrate_metadata
from datahub.core.read import LONG_SCHEMAS, STATIC_SCHEMAS

INFRA_TABLES = ("metadata", "missing", "sync_log", "sqlite_sequence")

# 自动建表时的元信息提示（不写的话会按日频猜测，过期判断会误报）
FREQ_HINT = {
    "etf_shares": ("D", "CN", 1),  # SSE: conservative next-day automated publication grace.
    "stock_daily": ("D", "CN", 0),
    "stock_consensus": ("SPARSE", "NONE", 1),  # Health uses complete-fetch sync time.
    "retail_sales_mom": ("M", "NONE", 15),
    "world_tension": ("D", "US", 0),
    # lag 20：WGC 月报 10 月数据 11-16 就能拿到；
    # 40 天时"对齐日"和"新鲜度宽限"双双过晚，且月频 lag≥周期会让 overdue 永不可达。
    "gold_etf_holdings": ("M", "NONE", 20),
    "gold_cot_net_long": ("W", "NONE", 0),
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


# Publication series whose observation calendar cannot be inferred from market/lag.
OBSERVATION_CALENDARS = dict.fromkeys(("usdcny", "usd_index", "fed_rate", "real_yield_10y"), "unknown")


MONEY_TABLES = ("m1_yoy", "m2_yoy", "m1_level", "m2_level")


def sync_period_metadata(con: sqlite3.Connection) -> None:
    """把已有表的频率、市场和发布宽限对齐到 FREQ_HINT，不扫描业务行。"""
    columns = {row[1] for row in con.execute("PRAGMA table_info(metadata)")}
    if not {"market", "lag_days", "observation_calendar"}.issubset(columns):
        migrate_metadata(con, commit=False)
    current = {row[0]: tuple(row[1:]) for row in con.execute(
        "SELECT name, freq, market, lag_days FROM metadata")}
    changes = [(freq, market, lag, name)
               for name, (freq, market, lag) in FREQ_HINT.items()
               if name in current and current[name] != (freq, market, lag)]
    if changes:
        con.executemany("UPDATE metadata SET freq=?, market=?, lag_days=? WHERE name=?", changes)

    calendars = dict(con.execute("SELECT name, observation_calendar FROM metadata"))
    changes = [(calendar, name) for name, calendar in OBSERVATION_CALENDARS.items()
               if name in calendars and calendars[name] != calendar]
    if changes:
        con.executemany("UPDATE metadata SET observation_calendar=? WHERE name=?", changes)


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
    # 登记为 EAV 的表：老库可能已被猜成 multi → 就地纠正（幂等）
    for name in EAV_TABLES:
        con.execute("UPDATE metadata SET kind='eav' WHERE name=? AND kind!='eav'", (name,))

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
    sync_period_metadata(con)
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


REPORT_KINDS = {"report_original": ("文档原件", "document", "PDF")}


def update_report_metadata(con: sqlite3.Connection) -> None:
    """Refresh counts and publication bounds without loading page text."""
    if not con.execute(
        "SELECT 1 FROM sqlite_master WHERE name='report_original'"
    ).fetchone():
        return
    from datahub.core.schema import METADATA_DDL, REPORT_COLUMNS

    con.execute(METADATA_DDL)
    for name, (display, kind, unit) in REPORT_KINDS.items():
        first, last, count = con.execute(
            "SELECT MIN(published_date), MAX(published_date), COUNT(*) FROM report_original"
        ).fetchone()
        con.execute("""
            INSERT INTO metadata(name, display, kind, freq, market, unit, columns, start_date, end_date, n_rows, note)
            VALUES (?, ?, ?, 'SPARSE', 'NONE', ?, ?, ?, ?, ?, '日期覆盖按原件发布日期')
            ON CONFLICT(name) DO UPDATE SET kind=excluded.kind, freq=excluded.freq,
            columns=excluded.columns, start_date=excluded.start_date, end_date=excluded.end_date,
            n_rows=excluded.n_rows, note=excluded.note
        """, (name, display, kind, unit, ",".join(REPORT_COLUMNS[name]), first, last, count))
