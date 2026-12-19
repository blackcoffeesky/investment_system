"""数据覆盖和新鲜度检查。"""

from __future__ import annotations

import sys
import sqlite3
from dataclasses import dataclass
from datetime import time, timedelta
from pathlib import Path

import pandas as pd

from datahub.core.schema import REPORT_TABLES
from datahub.core.conn import connect, connection
from datahub.core.metadata_maintenance import FREQ_HINT, OBSERVATION_CALENDARS
from datahub.registration import Registry, load_registry
from shared.utils.trading_calendar import last_closed_trading_day, trading_days

def _txt(v: object) -> str:
    """NULL / NaN → `""`，其余转成字符串。

    ⚠️ **不能用 `v or ""`**：`numpy.nan` 是**真值**，`nan or ""` 还是 nan，
    `str(nan)` 得到 `'nan'`，下游 `pd.Timestamp('nan')` → `NaT` →
    `trading_days('NaT', …)` 抛 `'NaTType' object has no attribute 'unit'`
    （2026-12-01 在真实库上就是被一张 `end_date=NULL` 的表搞崩的）。
    """
    if v is None:
        return ""
    try:
        if pd.isna(v):
            return ""
    except (TypeError, ValueError):     # 数组类/不可比较的对象
        pass
    return str(v)


def _int(v: object, default: int = 0) -> int:
    """NULL / NaN / 非数字 → `default`（`int(nan)` 会 ValueError）。"""
    txt = _txt(v)
    if not txt:
        return default
    try:
        return int(float(txt))
    except (TypeError, ValueError):
        return default


#: 本进程里"跳过冻结表"的通知只打一次（每次调用都打会淹掉真正的告警）
_FROZEN_ANNOUNCED = False


def _frozen_tables(registry: Registry | None = None) -> set[str]:
    """**有意停更**的表：所有源都标了 `frozen=True`。

    判据是 `Source.frozen`（**有意停更**），不是"有没有 enabled 的源"：
    `enabled=False` 也可能只是**手动节奏**（`shares_history` 季度跑、`adj_factor` 按需回填），
    那些表**必须继续被检查**——否则源悄悄停了没人知道。
    """
    registry = registry if registry is not None else load_registry()
    by_table: dict[str, list[bool]] = {}
    for _, dataset, schedule in registry.scheduled_sources():
        for table in dataset.tables:
            by_table.setdefault(table, []).append(schedule.frozen)
    return {table for table, flags in by_table.items() if all(flags)}


def _announce_frozen(frozen: set[str], skipped: list[str]) -> None:
    """**跳过要"响"一次**：否则以后有人问"为什么这三张不报了"，又得翻代码。"""
    global _FROZEN_ANNOUNCED
    if _FROZEN_ANNOUNCED or not skipped:
        return
    _FROZEN_ANNOUNCED = True
    # 前缀用 `[datahub]` 而不是 `[新鲜度]`：`freshness` 和 `check` 共用这一条通知
    print(f"[datahub] 跳过 {len(skipped)} 张已冻结的表（源 enabled=False，有意停更）："
          f"{' / '.join(sorted(skipped))}", file=sys.stderr)


def _period_end(freq: str, today: pd.Timestamp) -> pd.Timestamp | None:
    """最近一个"已结束的周期"的期末；不判过期的频率返回 None。

    - `D` → 上一工作日（周末不判过期）
    - `M` → 上月月末
    - `Q` → 上季末
    - `Y` → 上年末
    - `W` / `SPARSE` / 其它 → `None`（"该有了"没有定义，**有意不判**）
    """
    if freq == "D":
        d = today
        while d.weekday() >= 5:
            d -= pd.Timedelta(days=1)
        return d
    if freq == "M":
        return (today.replace(day=1) - pd.Timedelta(days=1)).normalize()
    if freq == "Q":
        q_end = today.to_period("Q").start_time - pd.Timedelta(days=1)
        return pd.Timestamp(q_end).normalize()
    if freq == "Y":
        return pd.Timestamp(year=today.year - 1, month=12, day=31)
    return None


def snapshot_tables(registry: Registry) -> set[str]:
    """Sources whose coverage advances on a successful observation, even with no changes."""
    return {table for _, ds, plan in registry.scheduled_sources()
            if plan.enabled and plan.freshness_from_sync for table in ds.tables}


def _sync_times(con) -> dict[str, str]:
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_log'").fetchone():
        return {}
    return {name: stamp for name, stamp in con.execute("SELECT name,last_at FROM sync_log") if stamp}


def _sync_health(name, stamp, now: pd.Timestamp, lag: int) -> dict:
    actual = ""
    if stamp:
        ts = pd.Timestamp(stamp)
        local = ts.tz_convert("Asia/Shanghai") if ts.tzinfo else ts
        if local.date() <= now.date():
            actual = local.date().isoformat()
    expected = now.date().isoformat()
    behind = (now.date() - pd.Timestamp(actual).date()).days if actual else 0
    stale = not actual or behind > 0
    overdue = not actual or behind > lag
    text = (f"{name} 尚无完整快照成功记录" if not actual else
            f"{name} 最近完整快照成功日 {actual}，落后 {behind} 天" if stale else "")
    return dict(actual=actual, expect=expected, synced_at=stamp, days_behind=behind,
                stale=stale, overdue=overdue, text=text)


def _covered_through(actual: pd.Timestamp, freq: str) -> pd.Timestamp:
    """Low-frequency dates label a period; keep the original date for display."""
    rule = {"M": "M", "Q": "Q", "Y": "Y"}.get(freq)
    return actual.to_period(rule).end_time.normalize() if rule else actual


def freshness(tables=None, *, today: str | pd.Timestamp | None = None,
              path: Path | None = None) -> list[dict]:
    """每张表一行：**是否过期（stale）** 与 **是否超出宽限（overdue）**。

    两个布尔量是**不同的事**，不要合成一个：

    | stale | overdue | 含义 | 该做什么 |
    |---|---|---|---|
    | False | False | 已是最新 | 无 |
    | True  | False | **不可抗力**：源还没发布，仍在 `lag_days` 宽限内 | 等，**不用报警** |
    | True  | True  | **忘记更新**：宽限**已过**（严格大于截止日）还没到 | 报警 / 查管线 |

    返回值每行：`table / freq / expect / actual / lag_days / stale / overdue /
    days_behind / text`。`freq` 必须带——下游（如月频卡的归档月）靠它筛
    `freq in ("M","Q")`，不要再去维护一份手写清单。

    - `tables=None` → `metadata` 里全部表
    - 表名不在 `metadata` 里 → **打印告警**
    - `static` / `eav`（没有日期轴）→ 跳过
    - `today` 可指定（测试用固定日期，不依赖真实今天）
    """
    from datahub.core.read import kind_of

    con = connect(path, timeout=5.0, readonly=True)
    try:
        meta = pd.read_sql("SELECT name, freq, lag_days, end_date, kind FROM metadata", con)
        sync_times = _sync_times(con)
    finally:
        con.close()
    if meta is None or not len(meta):
        return []
    now = pd.Timestamp(today).normalize() if today is not None else pd.Timestamp.today().normalize()
    idx = meta.set_index("name")
    names = list(tables) if tables is not None else [str(n) for n in idx.index]

    registry = load_registry()
    snapshots = snapshot_tables(registry)
    frozen = _frozen_tables(registry)
    skipped_frozen: list[str] = []
    out: list[dict] = []
    for t in names:
        if t in REPORT_TABLES and t in idx.index:
            out.append(_report_coverage(t, idx.loc[t]))
            continue
        if t not in idx.index:
            print(f"[新鲜度] 监控清单里的 {t!r} 不在 metadata 里（改名/删表了？"
                  f"这张表的新鲜度没人看）", file=sys.stderr)
            continue
        # 冻结表（有意停更）不参与新鲜度：报了只会误导
        if t in frozen:
            skipped_frozen.append(t)
            continue
        # static / eav 没有日期轴：不是"过期"，是"没有期"这个维度
        if _txt(idx.loc[t].get("kind")) in ("static", "eav"):
            continue
        row = idx.loc[t]
        freq = _txt(row.get("freq")) or "D"
        lag = _int(row.get("lag_days"))
        if t in snapshots:
            health = _sync_health(t, sync_times.get(t), _as_now(today).tz_convert("Asia/Shanghai"), lag)
            out.append(dict(table=t, freq=freq, lag_days=lag, **health))
            continue
        expect = _period_end(freq, now)
        if expect is None:                      # W / SPARSE：有意不判
            continue
        actual_s = _txt(row.get("end_date"))
        if not actual_s:
            continue
        actual = pd.Timestamp(str(actual_s))
        covered_through = _covered_through(actual, freq)
        stale = bool(covered_through < expect)
        # 宽限：**严格大于**才算"该到了"。
        # `expect + lag` 那天是**发布截止日**——数据可能当天收盘后才进库，
        # 把截止日当天算 overdue，会在"数据其实已经到了、只是还没抓"时误报；
        # 多宽限一天更稳（发布日晚入算正常）。
        overdue = bool(stale and now > expect + pd.Timedelta(days=lag))
        behind = max(0, (expect - covered_through).days)
        if not stale:
            text = ""
        elif overdue:
            text = (f"{t} 停在 {actual.date()}，期望至少 {expect.date()}"
                    f"（已超宽限 {lag} 天）")
        else:
            text = (f"{t} 停在 {actual.date()}，期望至少 {expect.date()}"
                    f"（源可能还没发布，在 {lag} 天宽限内）")
        out.append({
            "table": t, "freq": freq, "expect": str(expect.date()),
            "actual": str(actual.date()), "lag_days": lag,
            "stale": stale, "overdue": overdue,
            "days_behind": behind, "text": text,
        })
    _announce_frozen(frozen, skipped_frozen)
    return out


def _week_end(today: pd.Timestamp) -> pd.Timestamp:
    """上一个**完整自然周**的周日（本周未过完，不算"该有"）。"""
    monday = today - pd.Timedelta(days=int(today.weekday()))
    return (monday - pd.Timedelta(days=1)).normalize()


def data_health(today: "str | pd.Timestamp | None" = None,
                *, path: Path | None = None) -> list[dict]:
    """返回已登记数据表的**覆盖情况与新鲜度判定**（每表一行）。

    `ok` / `watch` / `alarm` 分别表示"已覆盖""落后但在宽限内""该报了"；
    **消息级别、阻塞与静音由调用方决定**——数据层只给判定，不做通知策略。

    与 `freshness()` 的分工：`freshness` 服务因果卡（字段与输出保持不变，`W`/`SPARSE`/空表按原样跳过）；
    这里把被静默跳过的情形也明确成一行（空表、缺元数据、冻结、按需）。

    每行的字段：

    | 字段 | 含义 |
    |---|---|
    | `table` | 表名 |
    | `freq` / `lag_days` / `kind` | metadata 原值（缺失时为空） |
    | `expect` / `actual` | 期望覆盖日 / 实际覆盖日（`""` = 没有） |
    | `empty` | 实际覆盖为空（**不再静默跳过**） |
    | `missing_meta` | intake 里登记了、metadata 里没有 |
    | `stale` / `overdue` | 是否落后于期望 / 是否超出宽限 |
    | `days_behind` | 落后天数 |
    | `category` | `auto`（有启用源）/ `manual`（手工导入）/ `on_demand`（源存在但不启用）/ `frozen`（有意停更）/ `static` / `eav` / `unknown` |
    | `level` | `ok` / `watch`（落后但在宽限内，别报）/ `alarm`（该报了） |
    | `text` | 可直接展示的原因（手工表带 intake 提示） |

    判据（**一处定义**）：

    - 期望覆盖日：`D` 上一交易日、`W` 上一完整周周日、`M` 上月月末、`Q` 上季末、`Y` 上年末；
      `SPARSE` 不用周期，改看"最久多久没动静"（`SPARSE_MAX_AGE`）
    - `overdue`：`today > expect + lag_days`（**严格大于**：发布日当天入库算正常）
    - 空表：`stale=overdue=True`，原因"无数据"——**运维必须看到它**
    - `frozen` / `static` / `eav`：`level=ok`，原因写明为什么不算过期
    """
    from datahub.core.read import kind_of  # noqa: F401  （保留给调用方一致性）

    con = connect(path, timeout=5.0, readonly=True)
    try:
        meta = pd.read_sql(
            "SELECT * FROM metadata", con)
        sync_times = _sync_times(con)
    finally:
        con.close()
    raw_now = _as_now(today)               # 带时区、**保留时刻**（收盘边界要用）
    now = raw_now.tz_localize(None).normalize()
    idx = meta.set_index("name") if meta is not None and len(meta) else pd.DataFrame()

    registry = load_registry()
    frozen = _frozen_tables(registry)
    snapshots = snapshot_tables(registry)
    # 源的分组：有启用源的算 auto；只有不启用源（且非 frozen）的算 on_demand
    auto: set[str] = set()
    on_demand: set[str] = set()
    for _, dataset, schedule in registry.scheduled_sources():
        (auto if schedule.enabled else on_demand).update(dataset.tables)
    on_demand -= auto
    on_demand -= frozen

    manual = registry.file_hints()

    # 监控范围 = metadata 表 ∪ 手工导入表 ∪ **源注册表里出现的所有表**。
    # 只按 metadata 遍历的话，"源登记了但表没建/元数据丢了"会被完全漏掉——
    # 那正是最该报的情形（抓取会失败、检查也没有它）。
    names = sorted(set(str(n) for n in idx.index) | set(manual) | auto | on_demand | frozen)
    out: list[dict] = []
    for name in names:
        if name in REPORT_TABLES:
            if name in idx.index:
                out.append(_report_coverage(name, idx.loc[name]))
            continue
        row = idx.loc[name] if name in idx.index else None
        kind = _txt(row.get("kind")) if row is not None else ""
        freq = _txt(row.get("freq")) if row is not None else ""
        lag = _int(row.get("lag_days")) if row is not None else 0
        actual_s = _txt(row.get("end_date")) if row is not None else ""

        if name in frozen:
            category = "frozen"
        elif kind in ("static", "eav"):
            category = kind
        elif name in auto:
            category = "auto"
        elif name in manual:
            category = "manual"
        elif name in on_demand:
            category = "on_demand"
        else:
            category = "unknown"

        item = {
            "table": name, "freq": freq, "lag_days": lag, "kind": kind,
            "expect": "", "actual": actual_s, "empty": False, "missing_meta": False,
            "stale": False, "overdue": False, "days_behind": 0,
            "category": category, "level": "ok", "text": "",
        }

        if row is None:                      # 源或手工登记了，但库里没有这张表
            item["missing_meta"] = True
            if category == "frozen":         # 本来就不抓，缺表不算问题
                item["text"] = "有意停更，不参与告警（无 metadata 记录）"
            else:
                item.update(empty=True, stale=True, overdue=True, level="alarm",
                            text=f"{name} 没有 metadata 记录（未建表或丢了登记）")
                if category == "manual":
                    item["text"] += f"（{manual[name]}）"
            out.append(item)
            continue

        if category in ("frozen", "static", "eav"):
            item["text"] = {"frozen": "有意停更，不参与告警",
                            "static": "静态表，没有日期轴",
                            "eav": "EAV 表，没有日期轴"}[category]
            out.append(item)
            continue

        if not actual_s:                     # 空表：**必须报**，不能静默跳过
            item.update(empty=True, stale=True, overdue=True, level="alarm",
                        text=f"{name} 还没有数据")
            if category == "manual":
                item["text"] += f"（{manual[name]}）" if manual.get(name) else ""
            out.append(item)
            continue

        if name in snapshots:
            health = _sync_health(name, sync_times.get(name), raw_now.tz_convert("Asia/Shanghai"), lag)
            item.update(health, business_actual=actual_s,
                        level="alarm" if health["overdue"] else "watch" if health["stale"] else "ok")
            out.append(item)
            continue

        actual = pd.Timestamp(actual_s)
        if freq == "SPARSE":
            max_age = SPARSE_MAX_AGE.get(name, SPARSE_MAX_AGE_DEFAULT)
            behind = max(0, (now - actual).days)
            stale = behind > max_age
            overdue = stale
            item.update(expect="", days_behind=behind, stale=stale, overdue=overdue,
                        level="alarm" if overdue else "ok")
            if overdue:
                item["text"] = f"{name} 已 {behind} 天没有新增（SPARSE 上限 {max_age} 天）"
        else:
            market = _txt(row.get("market")) or "CN"
            market = "CN" if market == "NONE" else market
            if freq == "D":
                expect = pd.Timestamp(last_closed_trading_day(raw_now, market))
            else:
                expect = _week_end(now) if freq == "W" else _period_end(freq, now)
            if expect is None:
                item["text"] = f"{name} 的频率 {freq!r} 没有'该有'的定义"
                out.append(item)
                continue
            covered_through = _covered_through(actual, freq)
            behind = max(0, (expect - covered_through).days)
            stale = bool(covered_through < expect)
            if freq == "D":
                # 日频的"该有"就是今天，但**今天还没跑**不是逾期。
                #
                # 两个单位不要混：
                #   · `lag_days` 是**日历天**（发布宽限，源那边的约定）
                #   · 余量是**交易日**（周末/节假日不产生新数据）
                # 所以：把日历天的宽限折成交易日（×5/7，向上取整），再加 2 个交易日的余量
                # （1 个给"当天还没收盘/没跑"，1 个给上一交易日晚入库）。
                # 交易日一律走共享日历（`market="CN"`），不用 `bdate_range`
                # ——后者只排周末，会把交易所休市的工作日算成"该有数据"。
                # 必须用**未归一化**的 now：归一化会把 16:00 变成 00:00，
                # 于是"当天未收盘"→ 退回上一交易日，少算一天。
                last_closed = expect
                if last_closed < actual:
                    bdays = 0
                else:
                    bdays = len(trading_days(
                        str((actual + pd.Timedelta(days=1)).date()),
                        str(last_closed.date()), market))
                allow_bd = -(-lag * 5 // 7) + 2      # 向上取整 + 2 个交易日余量
                overdue = bool(stale and bdays > allow_bd)
            elif freq == "W":
                # 周频的期望日（上期标签日 = 上一完整自然周的周日）每周都在后移，
                # `now > expect` 永远成立不了。改看**落后多少**：
                #   · 发布宽限 `lag_days`（日历天）
                #   · 再加一整周（7 天）：漏一期是常态（源按周发布），
                #     连续漏两期才是"该报了"
                # 边界：`behind == lag + 7` 仍算正常（差一天不报），严格大于才报。
                overdue = bool(stale and behind > lag + 7)
            else:
                overdue = bool(stale and now > expect + pd.Timedelta(days=lag))
            level = "alarm" if overdue else ("watch" if stale else "ok")
            item.update(expect=str(expect.date()), days_behind=behind,
                        stale=stale, overdue=overdue, level=level)
            if overdue:
                if freq in ("D", "W"):
                    item["text"] = (f"{name} 停在 {actual.date()}，期望至少 {expect.date()}"
                                    f"（已落后 {behind} 天，宽限 {lag} 天）")
                else:
                    item["text"] = (f"{name} 停在 {actual.date()}，期望至少 {expect.date()}"
                                    f"（已超宽限 {lag} 天）")
            elif stale:
                item["text"] = (f"{name} 停在 {actual.date()}，期望至少 {expect.date()}"
                                f"（源可能还没发布，在 {lag} 天宽限内）")
        if item["overdue"] and category == "manual" and manual.get(name):
            item["text"] += f"（{manual[name]}）"
        out.append(item)

    order = {"alarm": 0, "watch": 1, "ok": 2}
    out.sort(key=lambda r: (order.get(str(r["level"]), 3), str(r["table"])))
    return out


#: 各 SPARSE 表的过时阈值（天）。
#: `shares_history`（股本变动）：源是巨潮，正常季度内有新增；180 天没动静一定是源坏了。
SPARSE_MAX_AGE: dict[str, int] = {
    "shares_history": 180,
}
#: 没登记的 SPARSE 表用的兜底值
SPARSE_MAX_AGE_DEFAULT = 90


def _as_now(today: "str | pd.Timestamp | None" = None) -> pd.Timestamp:
    """`today` 参数 → 带时区的 `Timestamp`（默认现在）。

    ⚠️ **保留时间部分**：`last_closed_trading_day` 用"是否过 15:30"判断当天算不算
    "已收盘"。只保留日期会把它变成 00:00 → 永远算"未收盘" → 退回**前一个**交易日
    （`today="2026-11-20"` 会得到 `expected_latest=2026-11-19`，差一天）。
    """
    if today is None:
        return pd.Timestamp.now(tz="Asia/Shanghai")
    ts = pd.Timestamp(today)
    return ts.tz_localize("Asia/Shanghai") if ts.tzinfo is None else ts


def _report_coverage(table: str, meta: pd.Series) -> dict:
    actual = _txt(meta.get("end_date"))
    return {"table": table, "freq": "SPARSE", "kind": meta.get("kind"),
            "category": "document", "level": "ok", "actual": actual, "expect": "",
            "latest_publication": actual or None,
            "stale": False, "overdue": False, "days_behind": 0,
            "empty": not _int(meta.get("n_rows")), "missing_meta": False, "lag_days": 0,
            "text": "覆盖按原件发布日期，空发布日不计缺口"}


@dataclass(frozen=True)
class SourceCoverage:
    missing: tuple[tuple[str, str, str], ...] = ()
    unknown: str = ""
    partial: str = ""
    expected_end: str | None = None


def _exists(con: sqlite3.Connection, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _periods(freq: str, market: str, lag: int, low: str, now: pd.Timestamp, *, end: str | None = None) -> list[tuple[str, str]]:
    # Lag is in calendar days at the market, not a number of sessions.
    us = market in {"US", "NYSE", "NASDAQ"}
    local = now.tz_convert("America/New_York") if us else now
    released = local - pd.Timedelta(days=lag)
    if freq == "D":
        day = released.date()
        if market != "NONE" and released.time() < (time(16) if us else time(15, 30)):
            day -= timedelta(days=1)
        hi = min(now.date(), day).isoformat()
        hi = min(hi, end) if end else hi
        days = (pd.date_range(low, hi, freq="D") if market == "NONE" else
                trading_days(low, hi, market=market, strict=True)) if low <= hi else []
        return [(d.date().isoformat(), d.date().isoformat()) for d in days]
    if freq not in {"W", "M", "Q", "Y"}:
        raise ValueError(f"未声明 {freq} 的可靠可用期")
    edge = released.tz_localize(None).to_period(freq) - 1
    if end:
        limit = pd.Timestamp(end).to_period(freq)
        if limit.end_time.date().isoformat() > end:
            limit -= 1
        edge = min(edge, limit)
    periods = pd.period_range(pd.Timestamp(low).to_period(freq), edge, freq=freq)
    # Do not fetch a partly included first period: monthly data may be stamped at its start.
    return [(p.start_time.date().isoformat(), p.end_time.date().isoformat())
            for p in periods if p.start_time.date().isoformat() >= low]


def _missing(con: sqlite3.Connection, table: str,
             periods: list[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    exists = _exists(con, table)
    # Registered table names are owned by DataHub. Double the delimiter as a second guard.
    ident = '"' + table.replace('"', '""') + '"'
    return tuple((table, hi) for lo, hi in periods if not exists or con.execute(
        f"SELECT 1 FROM {ident} WHERE date >= ? AND date <= ? LIMIT 1", (lo, hi)
    ).fetchone() is None)


def coverage(path: Path, registry: Registry, *, start: str, end: str) -> dict[str, SourceCoverage]:
    """Report observed gaps inside the caller's explicit interval, without execution policy."""
    now = _as_now().tz_convert("Asia/Shanghai")
    low = start
    results: dict[str, SourceCoverage] = {}
    configured = [(src, dataset, schedule) for src, dataset, schedule in registry.scheduled_sources()
                  if schedule.enabled and not schedule.frozen and not schedule.freshness_from_sync]
    if not configured:
        return results
    if not path.is_file():
        return {src.id: SourceCoverage(unknown="业务库尚未初始化，请先显式初始化")
                                   for src, _, _ in configured}
    try:
        with connection(path, timeout=5.0, readonly=True) as con:
            meta = {}
            if _exists(con, "metadata"):
                columns = {row[1] for row in con.execute("PRAGMA table_info(metadata)")}
                obs_column = "observation_calendar" if "observation_calendar" in columns else "NULL"
                meta = {r[0]: tuple(r[1:]) for r in con.execute(
                    f"SELECT name, freq, market, lag_days, kind, {obs_column} FROM metadata")}
            for source, dataset, schedule in configured:
                try:
                    missing: list[tuple[str, str, str]] = []
                    expected_end = None
                    for table in dataset.tables:
                        stored = meta.get(table)
                        if schedule.result in ("static", "eav", "original") or (
                                stored and stored[3] in ("static", "eav", "original")):
                            raise ValueError(f"{table}: not a periodic observation table")
                        calendar = OBSERVATION_CALENDARS.get(table) or (stored[4] if stored else None)
                        if calendar == "unknown":
                            raise ValueError(f"{table}: observation calendar unknown")
                        contract = FREQ_HINT.get(table) or (stored[:3] if stored else None)
                        if not contract or contract[0] not in {"D", "W", "M", "Q", "Y"}:
                            raise ValueError(f"{table}: no reliable periodic metadata")
                        freq, market, lag = contract
                        if market not in {"CN", "US", "NONE", "NYSE", "NASDAQ"}:
                            raise ValueError(f"{table}: market calendar unknown")
                        periods = _periods(freq, calendar or market, int(lag or 0), low, now, end=end)
                        if periods:
                            expected_end = max(expected_end or periods[-1][1], periods[-1][1])
                        absent = set(_missing(con, table, periods))
                        missing.extend((table, lo, hi) for lo, hi in periods if (table, hi) in absent)
                    result = SourceCoverage(tuple(sorted(missing, key=lambda p: (p[1], p[0]))),
                                            expected_end=expected_end)
                    results[source.id] = result
                except Exception as exc:  # Calendar failures make coverage unknown, not complete.
                    results[source.id] = SourceCoverage(unknown=f"{type(exc).__name__}: {exc}")
    except Exception as exc:  # Unreadable coverage metadata must not change execution policy.
        results = {src.id: SourceCoverage(unknown=f"{type(exc).__name__}: {exc}") for src, _, _ in configured}
    return results
