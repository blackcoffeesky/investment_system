"""按 `SOURCES` 注册表更新各表。

    python -m datahub.fin.update                    # 全部启用项，更新到今天
    python -m datahub.fin.update --start 2024-01-01 --end 2026-10-01
    python -m datahub.fin.update --only vix,csi_all
    python -m datahub.fin.update --dry-run          # 只抓不写

流程
----
1. 遍历 `SOURCES` 里 `enabled` 的项，调 `func(start=, end=, table=, **params)`
2. `table` 含 `|` 时按列名拆成多张单列表（拆表是这里的职责）
3. 只 upsert、不删历史；日期截断到 `end`
4. 写完补齐 metadata、刷新起止日期与行数
5. 失败记日志并继续，不影响其他表
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

import pandas as pd

from datahub import DB_PATH, ROOT
from datahub.core.conn import connect
from datahub.core.schema import (DATA_DDL, EAV_TABLES, migrate_data_tables,
                                migrate_metadata)
from datahub.fin.read import (LONG_SCHEMAS, STATIC_SCHEMAS,
                              _long_columns, _static_columns)
from datahub.fin.sources import SOURCES, Source
from datahub.fin.sources.ashare import QuotaExhausted

MISSING_DIR = ROOT / "data" / "missing"

# 基础设施表：不是数据表，永远不该进 metadata。
# 漏掉一个，`fin.tables()` 就会多出一张假表（sync_log 就是这么混进来的）。
INFRA_TABLES = ("metadata", "missing", "sync_log", "sqlite_sequence")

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


def _write(con: sqlite3.Connection, table: str, obj, end: str) -> int:
    if isinstance(obj, pd.Series):
        s = obj.dropna()
        s.index = pd.to_datetime(s.index)
        s = s[s.index <= pd.Timestamp(end)]
        con.execute(f'CREATE TABLE IF NOT EXISTS "{table}" (date TEXT PRIMARY KEY, value REAL)')
        rows = [(str(i.date()), float(v)) for i, v in s.items()]
        con.executemany(f'INSERT OR REPLACE INTO "{table}"(date, value) VALUES (?,?)', rows)
        return len(rows)

    df = obj.copy()
    df.index = pd.to_datetime(df.index)
    df = df[df.index <= pd.Timestamp(end)].dropna(how="all")
    cols = [str(c) for c in df.columns]
    ddl = ", ".join(f'"{c}" REAL' for c in cols)
    con.execute(f'CREATE TABLE IF NOT EXISTS "{table}" (date TEXT PRIMARY KEY, {ddl})')

    # 源返回的列可能变多或变少（ETF 名单会增删）——补齐缺列，按显式列名插入。
    existing = [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]
    for c in cols:
        if c not in existing:
            con.execute(f'ALTER TABLE "{table}" ADD COLUMN "{c}" REAL')
    col_sql = ", ".join(f'"{c}"' for c in cols)
    ph = ",".join("?" * (len(cols) + 1))
    rows = [(str(i.date()), *[None if pd.isna(v) else float(v) for v in r])
            for i, r in df.iterrows()]
    # ⚠️ **不能**用 `INSERT OR REPLACE`：REPLACE = 删旧行 + 插新行，**本次没返回的列会变成
    # NULL**（`csi_all.amount` / `turnover` 就是这样从 3503 清成 0 的）
    # （`index_tx` 只回 5 列）。改成 `ON CONFLICT(date) DO UPDATE SET`：只更新本次返回的列。
    before = _column_counts(con, table, cols)
    con.executemany(
        f'INSERT INTO "{table}" (date, {col_sql}) VALUES ({ph}) '
        f'ON CONFLICT(date) DO UPDATE SET '
        + ", ".join(f'"{c}"=excluded."{c}"' for c in cols), rows)
    _warn_column_loss(con, table, before)
    return len(rows)


def write_eav(con: sqlite3.Connection, table: str, df: pd.DataFrame, *,
              commit: bool = True) -> int:
    """写 **EAV** 表（如 `finances`）：主键 `(thscode, report, abilities, index_id)`。

    为什么不复用 `write_long`：long 的主键是 `(code, date)`，而 EAV 没有日期轴、
    主键是 4 列；`value` 是 **TEXT**（接口返回的是字符串 `"89.12000000"`，
    保持原样入库，避免浮点往返丢精度）。
    """
    cols = ["thscode", "report", "abilities", "index_id", "value"]
    use = [c for c in cols if c in df.columns]
    if "value" in use:
        df = df.copy()
        df["value"] = df["value"].astype(str)
    sql = (f'INSERT INTO "{table}" ({", ".join(use)}) '
           f'VALUES ({", ".join("?" * len(use))}) '
           f'ON CONFLICT(thscode, report, abilities, index_id) DO UPDATE SET '
           + ", ".join(f"{c}=excluded.{c}" for c in use[3:]))
    con.executemany(sql, df[use].itertuples(index=False, name=None))
    if commit:
        con.commit()
    return len(df)


def _column_counts(con: sqlite3.Connection, table: str,
                   cols: list[str]) -> dict[str, int]:
    """各列当前的非空行数（列不存在时记 0）。写前调用，用于"列熔断"。"""
    out: dict[str, int] = {}
    for c in cols:
        try:
            out[c] = int(con.execute(f'SELECT COUNT("{c}") FROM "{table}"').fetchone()[0])
        except sqlite3.OperationalError:
            out[c] = 0
    return out


def _warn_column_loss(con: sqlite3.Connection, table: str,
                      before: dict[str, int]) -> list[str]:
    """**列熔断**：本次写入把某列从"大量有值"变成"全空"时，大声报警。

    整列从"大量有值"变成全空**不可能是正常业务**，只可能是源缺列 / 写路径错，
    所以宁可吵（事后才发现是补不回历史的）。
    """
    n = int(con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
    if n == 0:
        return []
    lost: list[str] = []
    for c, old in before.items():
        if old <= 0 or old <= n * 0.5:
            continue
        now = _column_counts(con, table, [c])[c]
        if now == 0:
            lost.append(c)
            print(f"[列熔断] {table}.{c} 非空 {old} → 0（本次写入把这一列清空了！"
                  f"源是不是没返回这一列？）", file=sys.stderr)
    return lost


def _ensure_meta(con: sqlite3.Connection, *, commit: bool = True) -> int:
    """给"有表但没有 metadata 行"的表补一条最小元数据。

    顺手两件事：老库补列（`migrate_metadata`）、把误登进 metadata 的基础设施表清掉。
    后者是自愈：上一次的 bug 把 `sync_log` 登记成了一张数据表，光改排除名单不够，
    已经落库的那一行得删掉，否则 `fin.tables()` / `check` 会一直带着它。
    """
    migrate_metadata(con)
    migrate_data_tables(con)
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
        freq, market, lag = FREQ_HINT.get(name, ("D", "NONE", 0))
        con.execute(
            "INSERT OR IGNORE INTO metadata(name, display, freq, unit, start_date,"
            " end_date, n_rows, note, kind, columns, market, lag_days)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (name, name, freq, "", "", "", 0, "自动创建", kind,
             ",".join(c for c in cols if c != "date"), market, lag))
        n += 1
    if commit:
        con.commit()
    return n


def _period_end(freq: str, today: pd.Timestamp, lag: int) -> pd.Timestamp | None:
    """按发布滞后计算最近一个应覆盖的已结束周、月、季或年。"""
    t = today - pd.Timedelta(days=max(int(lag), 0))
    f = str(freq or "D").upper()
    if f == "W":
        return (t - pd.Timedelta(days=t.weekday() + 1)).normalize()
    if f == "M":
        return (t.replace(day=1) - pd.Timedelta(days=1)).normalize()
    if f == "Q":
        q_start = t.replace(month=((t.month - 1) // 3) * 3 + 1, day=1)
        return (q_start - pd.Timedelta(days=1)).normalize()
    if f == "Y":
        return pd.Timestamp(year=t.year - 1, month=12, day=31)
    return None


def _last_synced(con: sqlite3.Connection, table: str) -> pd.Timestamp | None:
    try:
        row = con.execute("SELECT last_at FROM sync_log WHERE name=?", (table,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return pd.Timestamp(row[0]) if row and row[0] else None


def _period_of(day: object, freq: str) -> pd.Period | None:
    """日期 → 所属周、月、季或年。

    为什么不能直接比日期：`cn_money` 写的 `m1_*` 用**月初标签**（`2026-10-01` 代表 10 月），
    而"应到"是期末（`2026-10-31`）。直接比大小会把"已有 10 月数据"判成未覆盖 → 反复抓。
    比较**所属期**，月初 / 月末标签同属一期。
    """
    if day is None or str(day).strip() == "":
        return None
    rule = {"M": "M", "Q": "Q", "Y": "Y", "W": "W"}.get(freq.upper())
    return pd.Timestamp(str(day)[:10]).to_period(rule) if rule else None


def _source_due(con: sqlite3.Connection, s: "Source", tables: list[str],
                today: pd.Timestamp, *, sparse_days: int = 30) -> tuple[bool, list[str], str]:
    """**这个源**现在该不该调：任一张表"应到而未到" → 调一次。

    返回 `(due, triggered_by, why)`：

    - `triggered_by` 列出需要抓取的表。由事件间隔触发时可以为空。
    - `why` 记录已覆盖的日期或事件间隔，包括间隔已到期的情形。
    """
    triggered: list[str] = []
    covered: list[tuple[str, object, object]] = []
    oldest_sparse: pd.Timestamp | None = None
    sparse_days_eff = int(s.min_interval_days or sparse_days)

    for t in tables:
        row = con.execute("SELECT freq, lag_days, end_date FROM metadata WHERE name=?",
                          (t,)).fetchone()
        if row is None:                    # 还没元数据 = 首次
            triggered.append(t)
            continue
        freq = str(row[0] or "D").upper()
        lag, end = int(row[1] or 0), row[2]

        if freq == "D":
            triggered.append(t)
            continue
        if freq in ("SPARSE", "EVENT"):
            last = _last_synced(con, t)
            if last is None:
                triggered.append(t)
            elif oldest_sparse is None or last < oldest_sparse:
                oldest_sparse = last
            continue
        exp = _period_end(freq, today, lag)
        if exp is None:
            triggered.append(t)
            continue
        have, need = _period_of(end, freq), _period_of(exp, freq)
        if have is not None and need is not None and have >= need:
            covered.append((t, end, exp))
        else:
            triggered.append(t)

    if triggered:
        return True, triggered, ""
    if oldest_sparse is not None:          # 周期表均已覆盖，按最早的事件表同步时间判定
        age = (today - oldest_sparse.normalize()).days
        why = f"{age} 天前抓过（间隔 {sparse_days_eff} 天）"
        return (age >= sparse_days_eff), [], why
    if covered:
        t, end, exp = covered[0]
        return False, [], f"已覆盖 {t}={end}（应到 {exp.date()}）"
    return True, list(tables), ""


def _still_behind(con: sqlite3.Connection, tables: list[str],
                  today: pd.Timestamp) -> list[str]:
    """调用之后**仍落后**的表（列全空 / 最新有效值停在旧期）。

    用来如实报"调用了但没补齐"：只报落后的表名，不拿总行数冒充每表成果。
    """
    behind: list[str] = []
    for t in tables:
        row = con.execute("SELECT freq, lag_days FROM metadata WHERE name=?", (t,)).fetchone()
        if row is None:
            # 还没有 metadata（首次）→ 不知道"应到"是什么，**不算落后**
            # （`_ensure_meta` 会在本轮收尾补上）
            continue
        freq = str(row[0] or "D").upper()
        if freq in ("D", "SPARSE", "EVENT"):
            continue                      # 这两类不按"当期"判
        exp = _period_end(freq, today, int(row[1] or 0))
        if exp is None:
            continue
        # **用表里实际的最新日期**：metadata 的 end_date 要等本轮收尾才刷新，
        # 拿它判"是否补齐"会把刚写进去的数据当成没写。
        try:
            latest = con.execute(f'SELECT MAX(date) FROM "{t}"').fetchone()[0]
        except sqlite3.OperationalError:
            latest = None
        have, need = _period_of(latest, freq), _period_of(exp, freq)
        if have is None or (need is not None and have < need):
            behind.append(t)
    return behind


def _mark_synced(con: sqlite3.Connection, table: str, *, commit: bool = True) -> None:
    con.execute("INSERT OR REPLACE INTO sync_log(name, last_at) VALUES (?,?)",
                (table, pd.Timestamp.now().isoformat(timespec="seconds")))
    if commit:
        con.commit()


def _apply_note(con: sqlite3.Connection, s: Source, tables: list[str]) -> None:
    """把 Source.note / kind 落到 metadata。"""
    for t in tables:
        row = con.execute("SELECT note FROM metadata WHERE name=?", (t,)).fetchone()
        if row is None:
            continue
        note = s.note or row[0] or ""
        if s.kind == "manual" and "手工" not in str(note):
            note = f"手工维护；{note}" if note else "手工维护"
        con.execute("UPDATE metadata SET note=? WHERE name=?", (note, t))


def refresh_metadata(con: sqlite3.Connection, *, commit: bool = True) -> int:
    """按实际表内容重写 metadata 的起止日期与行数。

    `static` 表（如 `company`）没有日期轴：只统计行数，起止日期留空。
    以前统一跑 `MIN(date)`，static 表会抛 OperationalError 被静默跳过，
    于是 `company` 的 `n_rows` 永远停在 0。
    """
    n = 0
    for name, _kind in con.execute("SELECT name, kind FROM metadata").fetchall():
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


def run(start: str = "2000-01-01", end: str | None = None,
        only: list[str] | None = None, dry_run: bool = False,
        force: bool = False,
        param_override: dict[str, str] | None = None,
        today: str | None = None) -> pd.DataFrame:
    """跑一轮更新。

    `today`：可指定"今天是哪天"（默认现在）。**测试必须传**，否则结论随真实日期漂。
    `param_override`：**只影响本轮**的源参数覆盖（CLI 是 `--param k=v`）。
    用途是限量验证：`--only shares_history --param max_codes=20` 只抓 20 只跑通链路，
    不改 `SOURCES` 的注册值。
    """
    end = end or str(pd.Timestamp.today().date())
    picked = [s for s in SOURCES if s.enabled]
    if only:
        # **`--only` 里写错/写了手工表名，必须当场报错**。
        # 静默过滤成空集合会让调用方 `df["status"]` 炸出 `KeyError`，
        # 读起来像"源挂了"，实际是"这张表不归 update 管"——所以必须当场报错。
        known = {t for s in SOURCES for t in s.table.split("|")}
        known |= {s.table for s in SOURCES}
        unknown = [t for t in only if t not in known]
        if unknown:
            from datahub.fin.intake.registry import hint_for

            lines = []
            for t in unknown:
                hint = hint_for(t)
                if hint:
                    lines.append(f"  {t!r} 是**手工导入表**（不在 SOURCES 里）。{hint}")
                else:
                    lines.append(f"  {t!r} 不是已知表。当前 SOURCES：{sorted(known)}")
            raise ValueError("update --only 里有无法更新的表：\n" + "\n".join(lines))
        # **显式点名 = 现在就跑，不受 `enabled` 限制**。
        # `enabled=False` 的语义是"不参加每日全量"（`shares_history` 季度跑、
        # `adj_factor` 按需回填），不是"禁止运行"。之前这里从 `picked`（已按
        # enabled 过滤）里再筛 → `update --only shares_history` **静默什么都不做**，
        # 命令没报错、库里也没新行——静默失败。
        picked = [s for s in SOURCES if any(t in only for t in s.table.split("|"))]
        for s in picked:
            if s.frozen:
                print(f"  [warn] {s.table} 标记为「有意停更」（frozen=True），仍按你的点名执行")

    from datahub.core.conn import connect as _connect
    con = None if dry_run else _connect()
    if con is not None:
        con.executescript(DATA_DDL)
        # **源跑之前先建表**：源可能要读"库里最新日期"做增量，干净库上表还不存在
        ensure_tables(con, sorted({t for s in picked for t in s.table.split("|")}))

    results = []
    today = (pd.Timestamp(today).normalize() if today
             else pd.Timestamp.today().normalize())
    for s in picked:
        tables = [t.strip() for t in s.table.split("|")]

        # **按该源全部表判断**：任一张"应到而未到"就调一次；全覆盖才跳过
        triggered: list[str] = list(tables)
        why = ""
        if con is not None and not force:
            due, triggered, why = _source_due(con, s, tables, today)
            if not due:
                print(f"  {tables[0]:22s} 跳过  {why}")
                results.append({"table": s.table, "status": "跳过", "rows": 0, "msg": why,
                                "tables": tables, "triggered_by": [], "partial": [],
                                "_called": False})
                continue

        # 失败时如实报"卡在哪一步"：source（还没拿到数据）→ data（写入）→ sync（同步记录）
        committed: dict[str, int] = {}     # 本次**真正 commit 成功**的表 → 行数
        stage = "source"
        try:
            # transient 失败（网络抖动）**先重试 2 次**（1s/3s）再判失败
            from datahub.fin.retry import call_with_retry

            _params = {**s.params, **(param_override or {})}
            obj = call_with_retry(
                lambda: s.func(start=start, end=end, table=tables[0], **_params),
                on_retry=lambda n, exc: print(
                    f"  {tables[0]:22s} 第 {n} 次重试（{type(exc).__name__}）"))

            # 源合法地"今天没数据"会返回空表。
            #  **明确确认无新增**（`declares_unchanged`）→ `无新增` + 推进 sync_log；
            #  否则 → `跳过` + **不推进**（盘中空、盘后重跑要能真抓）。
            if obj is None or (hasattr(obj, "__len__") and len(obj) == 0):
                if s.declares_unchanged and not dry_run:
                    # **一个同步单元**：全部 `sync_log` 写完后一次提交，
                    # 否则第二张表失败时第一张已经推进（跨表不一致）。
                    stage = "sync"
                    try:
                        for t in tables:
                            _mark_synced(con, t, commit=False)
                        con.commit()
                    except Exception:  # noqa: BLE001
                        try:
                            con.rollback()
                        except Exception:  # noqa: BLE001
                            pass
                        raise
                    msg = "源确认无新增"
                    print(f"  {tables[0]:22s} 无新增  {s.func.__name__}")
                    results.append({"table": s.table, "status": "无新增", "rows": 0,
                                    "msg": msg, "tables": tables,
                                    "triggered_by": triggered, "partial": [],
                                    "_called": True})
                else:
                    msg = "本次返回空，原因未确认（下次仍会尝试）"
                    print(f"  {tables[0]:22s} 跳过  {msg}  {s.func.__name__}")
                    results.append({"table": s.table, "status": "跳过", "rows": 0, "msg": msg,
                                    "tables": tables, "triggered_by": triggered,
                                    "partial": [], "_called": True})
                continue

            # ---- 多表源：逐表写、**逐表 commit**；某表失败 → 如实报 partial ----
            if isinstance(obj, pd.DataFrame) and len(tables) > 1:
                lack = [t for t in tables if t not in obj.columns]
                if lack:
                    raise KeyError(f"{s.func.__name__} 返回的列里没有 {lack}；"
                                   f"实际列 {list(obj.columns)}")
                try:
                    for t in tables:
                        if dry_run:
                            print(f"  [dry] {t:22s} single {len(obj[t].dropna()):5d} 行  "
                                  f"{s.func.__name__}#{t}")
                            committed[t] = int(len(obj[t].dropna()))
                        else:
                            n = _write(con, t, obj[t], end)
                            con.commit()          # 逐表提交：后表失败时前表已落库
                            committed[t] = n
                            print(f"  {t:22s} single +{committed[t]:5d} 行  {s.func.__name__}#{t}")
                except Exception as exc:  # noqa: BLE001
                    # **部分提交**：已 commit 的表留着，回滚当前未提交的写入，
                    # 如实报 `committed` / `rows`（失败时也带上已提交的行数），
                    # `partial` 仍是"仍未覆盖"的表；**不推进 sync_log**（下次重试）。
                    try:
                        con.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                    from datahub.fin.retry import classify_error

                    done = sum(committed.values())
                    partial = _still_behind(con, tables, today)
                    msg = (f"部分提交：已写入 {'、'.join(f'{k}={v}' for k, v in committed.items()) or '无'}；"
                           f"失败 {type(exc).__name__}: {str(exc)[:100]}")
                    results.append({"table": s.table, "status": "失败", "rows": done,
                                    "msg": msg, "kind": classify_error(exc),
                                    "tables": tables, "triggered_by": triggered,
                                    "committed": committed, "partial": partial,
                                    "_called": True})
                    print(f"  {s.table:22s} 失败（部分提交 {done} 行）  {msg}")
                    if not dry_run:
                        MISSING_DIR.mkdir(parents=True, exist_ok=True)
                        with (MISSING_DIR / "update_failures.log").open(
                                "a", encoding="utf-8") as f:
                            f.write(f"[{pd.Timestamp.now():%Y-%m-%d %H:%M}] {s.table}\t{msg}\n")
                    continue
                if not dry_run:
                    # **同步单元**：`_mark_synced` / `_apply_note` 都不各自提交，
                    # 由这里一次提交——否则会把别的源的挂起写入顺手带进去。
                    stage = "sync"
                    for t in tables:
                        _mark_synced(con, t, commit=False)
                    _apply_note(con, s, tables)
                    con.commit()
                    stage = "done"
                partial = [] if dry_run else _still_behind(con, tables, today)
                results.append({"table": s.table, "status": "dry" if dry_run else "ok",
                                "rows": sum(committed.values()), "committed": committed,
                                "msg": f"拆分为 {len(tables)} 表；" +
                                       ("仍未覆盖：" + "、".join(partial) if partial else "全部覆盖"),
                                "tables": tables, "triggered_by": triggered,
                                "partial": partial, "_called": True})
                continue

            if s.shape in ("long", "static", "eav"):
                writer = (write_long if s.shape == "long"
                          else write_eav if s.shape == "eav" else write_static)
                if dry_run:
                    print(f"  [dry] {tables[0]:22s} {s.shape:6s} {len(obj):5d} 行  {s.func.__name__}")
                    results.append({"table": s.table, "status": "dry", "rows": len(obj),
                                    "msg": "", "tables": tables,
                                    "triggered_by": triggered, "partial": [],
                                    "_called": True})
                    continue
                # 数据单元：writer 不提交，由这里提交
                stage = "data"
                n = writer(con, tables[0], obj, commit=False)
                con.commit()                  # 数据单元：**先提交，成功了才计数**
                committed[tables[0]] = n
                # 同步单元：sync_log + note 同一次提交
                stage = "sync"
                _mark_synced(con, tables[0], commit=False)
                _apply_note(con, s, tables)
                con.commit()
                print(f"  {tables[0]:22s} {s.shape:6s} +{n:5d} 行  {s.func.__name__}")
                partial = _still_behind(con, tables, today)
                results.append({"table": s.table, "status": "ok", "rows": n,
                                "msg": (f"仍未覆盖：{'、'.join(partial)}" if partial else ""),
                                "tables": tables, "triggered_by": triggered,
                                "partial": partial, "_called": True})
                continue

            kind = "multi" if isinstance(obj, pd.DataFrame) else "single"
            if dry_run:
                print(f"  [dry] {tables[0]:22s} {kind:6s} {len(obj):5d} 行  {s.func.__name__}")
                results.append({"table": s.table, "status": "dry", "rows": len(obj), "msg": "",
                                "tables": tables, "triggered_by": triggered,
                                "partial": [], "_called": True})
                continue
            # 数据单元：`_write` 自己不提交，这里提交（立刻释放写锁：
            # 源函数内部可能还要读库）
            stage = "data"
            n = _write(con, tables[0], obj, end)
            con.commit()                  # 数据单元：先提交，成功了才计数
            committed[tables[0]] = n
            # 同步单元
            stage = "sync"
            _mark_synced(con, tables[0], commit=False)
            _apply_note(con, s, tables)
            con.commit()
            print(f"  {tables[0]:22s} {kind:6s} +{n:5d} 行  {s.func.__name__}")
            partial = _still_behind(con, tables, today)
            results.append({"table": s.table, "status": "ok", "rows": n,
                            "msg": (f"仍未覆盖：{'、'.join(partial)}" if partial else ""),
                            "tables": tables, "triggered_by": triggered,
                            "partial": partial, "_called": True})
        except Exception as e:  # noqa: BLE001
            from datahub.fin.retry import classify_error

            # **事务收尾**：回滚当前未提交单元；已提交的数据/同步记录保留
            if con is not None:
                try:
                    con.rollback()
                except Exception:  # noqa: BLE001
                    pass
            detail = f"{type(e).__name__}: {str(e)[:120]}"
            done = sum(committed.values())
            if stage == "data":
                msg = f"写入失败（本次未提交部分已回滚）：{detail}"
            elif stage == "sync":
                msg = f"数据已提交；写同步记录失败：{detail}"
            else:
                msg = detail
            # `kind`：`transient`（网络/超时/5xx/限流）还是 `structural`（其余）。
            # 上层据此决定"降级成 warn"还是"报 error"——**拿不准归 structural**。
            partial = [] if con is None else _still_behind(con, tables, today)
            results.append({"table": s.table, "status": "失败", "rows": done, "msg": msg,
                            "kind": classify_error(e), "stage": stage,
                            "committed": dict(committed), "tables": tables,
                            "triggered_by": triggered, "partial": partial, "_called": True})
            print(f"  {s.table:22s} 失败  {msg}")
            if not dry_run:
                MISSING_DIR.mkdir(parents=True, exist_ok=True)
                with (MISSING_DIR / "update_failures.log").open("a", encoding="utf-8") as f:
                    f.write(f"[{pd.Timestamp.now():%Y-%m-%d %H:%M}] {s.table}\t{msg}\n")

    if con is not None:
        # 收尾的元数据刷新是**独立单元**：数据早已提交，失败只影响"表清单/行数"的准确性。
        # 用 `stage="meta"` 单独报出来，不与数据失败混为一谈。
        try:
            # **同一个事务**：建/补 metadata 行 + 刷新起止日期，要么都生效要么都不生效
            _ensure_meta(con, commit=False)
            n = refresh_metadata(con, commit=False)
            con.commit()
            print(f"\n元数据刷新：{n} 张表")
        except Exception as exc:  # noqa: BLE001
            try:
                con.rollback()
            except Exception:  # noqa: BLE001
                pass
            msg = f"元数据刷新失败（数据已提交）：{type(exc).__name__}: {str(exc)[:120]}"
            results.append({"table": "<metadata>", "status": "失败", "rows": 0, "msg": msg,
                            "kind": "structural", "stage": "meta", "committed": {},
                            "tables": [], "triggered_by": [], "partial": [],
                            "_called": True})
            print(f"  [warn] {msg}")
        finally:
            con.close()

    return pd.DataFrame(results)


def backfill(table: str, *, chunk_calls: int = 10, **kw) -> dict:
    """**逐批落库**地跑一个源（只对"一次抓一批"的源有意义）。

    和 `run()` 的区别：`run()` 是"源函数全部返回后写一次"，中途被杀就颗粒无收
    （100 次调用、1000 只全白抓）。这里每落一批就
    `write_long` + `commit`，中断只丢最后不足一批的部分。

    续跑不靠状态：源函数本身只抓"库里还没有的 code"，重跑自然接着补。
    `kw` 透传给源函数（如 `max_calls=` / `max_codes=` / `chunk_codes=`）。
    """
    src = next((s for s in SOURCES if s.table == table), None)
    if src is None:
        raise KeyError(f"没有注册表 {table!r}；可用：{[s.table for s in SOURCES]}")

    con = connect()
    con.executescript(DATA_DDL)
    _ensure_meta(con)                    # flush 里要写 sync_log，先保证表在
    written = [0]
    chunks = [0]

    def flush(df: pd.DataFrame) -> None:
        if not isinstance(df, pd.DataFrame) or df.empty:
            return
        # **一批 = 一个事务**：数据 + `sync_log` 一次提交（中断后"跑到哪了"是准的）；
        # metadata 的起止日/行数是**独立单元**，失败只 warn，不回滚已落库的数据。
        try:
            n = write_long(con, table, df, commit=False)
            _mark_synced(con, table, commit=False)
            con.commit()              # **一批 = 一个事务**；提交成功了才计数
        except Exception:  # noqa: BLE001
            try:
                con.rollback()
            except Exception:  # noqa: BLE001
                pass
            print(f"  [warn] 第 {chunks[0] + 1} 批提交失败（已回滚）：本批行数不计、sync_log 不推进")
            raise
        written[0] += n
        chunks[0] += 1
        try:
            refresh_metadata(con, commit=False)
            con.commit()
        except Exception as exc:  # noqa: BLE001
            try:
                con.rollback()
            except Exception:  # noqa: BLE001
                pass
            print(f"  [warn] 落库后刷新元数据失败（数据已提交）：{type(exc).__name__}: {exc}")
        print(f"  落库第 {chunks[0]} 批：累计 {written[0]} 行")

    try:
        try:
            rest = src.func(table=table, on_chunk=flush,
                            chunk_calls=chunk_calls, **src.params, **kw)
            flush(rest)                      # 收尾：最后不足一批的行
        except QuotaExhausted as exc:
            # 额度用完是确定性的：不再重试、也不让异常冒出去，
            # 把已经落库的部分留下，明天续跑（续跑只看"库里缺哪些 code"）。
            print(f"  {table}：{exc}")
            print(f"  {table}：今日额度用完，本次已落库 {written[0]} 行；明天续跑")
        if not written[0]:
            print(f"  {table}：这次没有可抓的（库里已齐 / 上游无数据 / 额度用完）")
            return {"table": table, "rows": 0, "chunks": 0}
        _apply_note(con, src, [table])
        return {"table": table, "rows": written[0], "chunks": chunks[0]}
    finally:
        # 收尾必须无条件做：数据可能已经变了（部分落库后被打断/额度用完），
        # 而 `metadata.n_rows` 和 `sync_log.last_at` 留在旧值就是"看起来有、其实是旧的"
        # （否则 /data 页会显示 84 行、实际库里 900 行）。
        try:
            # 此时没有挂起写入，`_ensure_meta` 自己提交是安全的
            _ensure_meta(con, commit=True)
            refresh_metadata(con, commit=False)
            if written[0]:
                _mark_synced(con, table, commit=False)
            con.commit()
        except Exception as exc:  # noqa: BLE001
            try:
                con.rollback()
            except Exception:  # noqa: BLE001
                pass
            print(f"  [warn] 收尾刷新失败（数据已逐批提交）：{type(exc).__name__}: {exc}")
        con.close()


# ======================================================================
# 写库：long / static。表结构（列名+类型）在 read.py，那里是唯一出处。
# ======================================================================
def ensure_tables(con: sqlite3.Connection, tables: list[str]) -> list[str]:
    """**建表**（幂等）：long / static 表按 schema 建好，再补新列。

    为什么必须有这一步：源函数可能要读"库里已有的最新日期"来做增量，
    而 `write_long` 里才建表就太晚了——`shares_history` 在**干净库**上就是这样
    炸的（`OperationalError: no such table`）。
    建表不该由人手动 `CREATE TABLE`，也不该等第一次写入。
    """
    made: list[str] = []
    for t in tables:
        if t in LONG_SCHEMAS:
            con.executescript(_ddl_long(t))
            _ensure_long_columns(con, t)
            made.append(t)
        elif t in STATIC_SCHEMAS:
            con.executescript(_ddl_static(t))
            made.append(t)
    if made:
        con.commit()
    return made


def _ensure_long_columns(con: sqlite3.Connection, table: str) -> list[str]:
    """给**已存在**的 long 表补上 `LONG_SCHEMAS` 里新登记的列（幂等）。

    `CREATE TABLE IF NOT EXISTS` 对老库什么都不做，所以加列必须显式 ALTER，
    否则新列永远写不进去（`write_long` 按 schema 拼列名 → no such column）。
    """
    have = {r[1] for r in con.execute(f'PRAGMA table_info("{table}")')}
    added: list[str] = []
    for col, typ in LONG_SCHEMAS[table].items():
        if col not in have:
            con.execute(f'ALTER TABLE "{table}" ADD COLUMN "{col}" {typ}')
            added.append(col)
    return added


def _ddl_long(table: str) -> str:
    cols = ", ".join(f"{c} {t}" for c, t in LONG_SCHEMAS[table].items())
    return (f'CREATE TABLE IF NOT EXISTS "{table}" (\n'
            f'    code TEXT NOT NULL,\n    date TEXT NOT NULL,\n'
            f'    {cols},\n    PRIMARY KEY (code, date))\n')


def _ddl_static(table: str) -> str:
    cols = ", ".join(f"{c} {t}" for c, t in STATIC_SCHEMAS[table].items())
    return (f'CREATE TABLE IF NOT EXISTS "{table}" (\n'
            f'    code TEXT PRIMARY KEY,\n    {cols}\n)')


def write_long(con: sqlite3.Connection, table: str, df: pd.DataFrame, *,
               commit: bool = True) -> int:
    """写 long 表（upsert）。df 需含 code / date 及已登记字段。"""
    con.executescript(_ddl_long(table))
    # 补列与插入**同一事务**是合法的（实测：回滚会把 `ALTER TABLE` 加的列一起撤掉），
    # 所以这里**不提交**——事务边界由调用方决定。
    _ensure_long_columns(con, table)
    con.execute(f'CREATE INDEX IF NOT EXISTS "idx_{table}_date" ON "{table}"(date)')
    cols = _long_columns(table)
    use = ["code", "date"] + [c for c in cols if c in df.columns]
    frame = df[use].copy()
    frame["date"] = pd.to_datetime(frame["date"]).dt.strftime("%Y-%m-%d")
    sql = (f'INSERT INTO "{table}" ({", ".join(use)}) '
           f'VALUES ({", ".join("?" * len(use))}) '
           f'ON CONFLICT(code, date) DO UPDATE SET '
           + ", ".join(f"{c}=excluded.{c}" for c in use[2:]))
    con.executemany(sql, frame.itertuples(index=False, name=None))
    if commit:
        con.commit()
    return len(frame)


def write_static(con: sqlite3.Connection, table: str, df: pd.DataFrame, *,
                 commit: bool = True) -> int:
    """写 static 表（按 code upsert）。"""
    con.executescript(_ddl_static(table))
    cols = _static_columns(table)
    use = ["code"] + [c for c in cols if c in df.columns]
    frame = df[use].copy()
    sql = (f'INSERT INTO "{table}" ({", ".join(use)}) '
           f'VALUES ({", ".join("?" * len(use))}) '
           f'ON CONFLICT(code) DO UPDATE SET '
           + ", ".join(f"{c}=excluded.{c}" for c in use[1:]))
    con.executemany(sql, frame.itertuples(index=False, name=None))
    if commit:
        con.commit()
    return len(frame)


# ======================================================================
# 命令行。**必须放在文件最后**：`python -m datahub.fin.update` 会在这里
# 立刻执行 `backfill()`，而 `backfill` 的 `flush` 要用上面定义的 `write_long`
# ——主块放在定义之前会 NameError（`--backfill` 100 次调用
# 全白跑，因为 `write_long` 还"不存在"）。
# ======================================================================
if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2000-01-01", help="起始日期")
    ap.add_argument("--end", default=None, help="截止日期（默认今天）")
    ap.add_argument("--only", default=None, help="只更新这些表，逗号分隔")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="忽略频率判断，强制更新")
    ap.add_argument("--param", action="append", default=[], metavar="KEY=VALUE",
                    help="临时覆盖源参数（可重复）——限量验证用，"
                         "如 --param max_codes=20")
    ap.add_argument("--backfill", default=None,
                    help="逐批落库地回填这张表；配合 --max-calls")
    ap.add_argument("--max-calls", type=int, default=100,
                    help="--backfill 时本轮最多打几次接口（默认 100 = 专业版日额度）")
    ap.add_argument("--chunk-calls", type=int, default=10,
                    help="--backfill 时每几次接口落一次库（默认 10）")
    a = ap.parse_args()
    params: dict[str, str] = {}
    for kv in a.param:
        k, _, v = kv.partition("=")
        if not k:
            ap.error(f"--param 需要 KEY=VALUE，收到 {kv!r}")
        params[k.strip()] = v.strip()
    if a.backfill:
        print(backfill(a.backfill, chunk_calls=a.chunk_calls, max_calls=a.max_calls))
        raise SystemExit(0)
    df = run(start=a.start, end=a.end,
             only=[x.strip() for x in a.only.split(",")] if a.only else None,
             dry_run=a.dry_run, force=a.force,
             param_override=params or None)
    print("\n汇总：")
    print(df.groupby("status").size().to_string())
