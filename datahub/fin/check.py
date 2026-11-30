"""完整性检查：用交易日历判断"该有的日期有没有缺"。

    python -m datahub.fin.check              # 列出问题
    python -m datahub.fin.check --ack vix:2026-10-20 --reason "美股休市数据源未更新"

判定逻辑
--------
1. 按 metadata 的 `freq` + `market` 生成"应该存在的日期"（交易日历 + 频率聚合）
2. 与表里实际存在的日期做差
3. 减掉 `missing` 表里**已人工确认**的缺口
4. 剩下的才报出来
5. 低频表（M/Q/Y）**按周期**比对：同一个月两行（月初 + 月末）报「同月多行」，
   算**重复**不算缺口——按天比会把月初那批误报成「历史缺口」
6. 只报不改：这里从不修改任何表

`missing` 只有一张表，不论频率；没有缺口时它是空的。
"""

from __future__ import annotations

import sys

import argparse
import sqlite3
from pathlib import Path
from typing import cast

import pandas as pd

from datahub import DB_PATH
import pandas as pd

from datahub.core.schema import DATA_DDL, EAV_TABLES
# 交易日历**只有一份**，在 `shared/utils/trading_calendar.py`；这里只 import，不再定义。
# 这里只 import，不再定义——同名重定义会静默覆盖，让缺口检查整体失效。
# 低频表按**周期**比对，不按天（天比会把"月初 + 月末"两行误判成缺口）
_PERIOD = {"M": "M", "Q": "Q", "Y": "Y"}
_DUP_LABEL = {"M": "同月", "Q": "同季", "Y": "同年"}

from shared.utils.trading_calendar import (
    expected_periods,
    is_trading_day,
    last_closed_trading_day,
    trading_days,
)


def _conn(path: Path | None = None) -> sqlite3.Connection:
    con = sqlite3.connect(str(path or DB_PATH))
    con.row_factory = sqlite3.Row
    return con


def missing_table(path: Path | None = None) -> pd.DataFrame:
    with _conn(path) as con:
        con.executescript(DATA_DDL)
        return pd.read_sql("SELECT * FROM missing ORDER BY name, date", con)


def ack(name: str, dates: list[str], reason: str = "", path: Path | None = None) -> int:
    """登记"这些缺口是已知的、正常的"。"""
    con = _conn(path)
    con.executescript(DATA_DDL)
    now = pd.Timestamp.now().strftime("%Y-%m-%d %H:%M")
    rows = [(name, str(pd.Timestamp(d).date()), reason, now) for d in dates]
    con.executemany("INSERT OR REPLACE INTO missing(name, date, reason, noted_at) VALUES (?,?,?,?)", rows)
    con.commit()
    con.close()
    return len(rows)



def _eav_expected_period(today: "pd.Timestamp | None" = None) -> str:
    """最近一期**已披露完成**的报告期：上一季度（`2026-11-17` → `2026-3`）。"""
    t = today or pd.Timestamp.today()
    q = (t.month - 1) // 3 + 1          # 当前季度
    if q == 1:                          # Q1 的上一期是去年 Q4
        return f"{t.year - 1}-4"
    return f"{t.year}-{q - 1}"


def _check_eav(con, name: str, spec: dict) -> tuple[dict, list[str]]:
    """EAV 表的检查：**不 read**，直接按真实结构查。

    EAV 的写入路径与读取路径不同形：写入用 `write_eav`，**读取没有通用 `read`**。
    把 EAV 当普通表去 `read` 会抛 `DatabaseError`，并让整条 validate 流水线被 block。
    """
    pk = [str(c) for c in (spec.get("pk") or ())]
    ent = str(spec.get("entity") or "")
    per = str(spec.get("period") or "")
    info: dict = {}
    info["rows"] = int(con.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
    if ent:
        info["entities"] = int(con.execute(
            f'SELECT COUNT(DISTINCT "{ent}") FROM "{name}"').fetchone()[0])
    if per:
        info["periods"] = int(con.execute(
            f'SELECT COUNT(DISTINCT "{per}") FROM "{name}"').fetchone()[0])
        info["latest"] = con.execute(f'SELECT MAX("{per}") FROM "{name}"').fetchone()[0]

    issues: list[str] = []
    if pk:
        dup = con.execute(
            f'SELECT COUNT(*) FROM (SELECT 1 FROM "{name}" GROUP BY '
            + ", ".join(f'"{c}"' for c in pk) + " HAVING COUNT(*) > 1)").fetchone()[0]
        if dup:
            issues.append(f"主键重复 {dup} 组")
    if per and info.get("latest"):
        want = _eav_expected_period()
        if str(info["latest"]) < want:
            issues.append(f"最新报告期 {info['latest']} 落后于预期 {want}")
    return info, issues


def run(path: Path | None = None, recent_days: int = 90,
        today: str | pd.Timestamp | None = None) -> pd.DataFrame:
    """返回问题清单。

    `recent_days`：只有最近这么多天内的缺口算"问题"（多半是忘了更新）；
    更早的缺口单独计数——那是历史源数据留下的，不是运维该天天盯的。

    `today`：**可指定"今天是哪天"**（默认现在）。不传的话整个结果随真实日期变，
    测试与回归都不复现。
    """
    con = _conn(path)
    meta = cast(pd.DataFrame, pd.read_sql("SELECT * FROM metadata", con))
    con.executescript(DATA_DDL)
    acked = cast(pd.DataFrame, pd.read_sql("SELECT name, date FROM missing", con))
    con.close()

    ack_map: dict[str, set[str]] = {}
    for r in acked.to_dict("records"):
        ack_map.setdefault(str(r["name"]), set()).add(str(r["date"]))

    import datahub.fin as fin

    _today = _as_now(today).normalize()
    cutoff = str((_today - pd.Timedelta(days=recent_days)).date())
    # **有意冻结的表**（`Source.frozen=True`）不参与 check：它们不是"忘了跑"，
    # 报出来只会和 `freshness` 的结论互相打脸。过滤**必须在**，别删。
    frozen = _frozen_tables()
    skipped_frozen: list[str] = []
    rows = []
    for m in meta.to_dict("records"):
        name = m["name"]
        # **登记表第一优先**：`metadata.kind` 是可被写坏的缓存（服务器上就还是 multi）
        spec = EAV_TABLES.get(name)
        if spec is not None or str(m["kind"] or "") == "eav":
            if not spec:
                rows.append({"name": name, "freq": "EAV",
                             "issues": "eav 表没在 schema.EAV_TABLES 里登记"})
                continue
            con2 = _conn(path)
            try:
                info, issues = _check_eav(con2, name, spec)
            finally:
                con2.close()
            if issues:
                rows.append({"name": name, "freq": "EAV", "n": info.get("rows", ""),
                             "issues": "；".join(issues)})
            else:
                print(f"  {name}: ok（eav，{info.get('rows'):,} 行 / "
                      f"{info.get('entities', '?')} 只 / {info.get('periods', '?')} 期，"
                      f"最新 {info.get('latest')}）")
            continue
        if name in frozen:
            skipped_frozen.append(name)
            continue
        try:
            obj = fin.read(name, path=path)
        except Exception as e:  # noqa: BLE001
            rows.append({"name": name, "issues": f"读取失败 {type(e).__name__}"})
            continue
        if len(obj) == 0:
            rows.append({"name": name, "issues": "空表"})
            continue

        if str(m["kind"] or "single") == "long":
            # long 表一行一个 (标的, 日期)：只关心"有哪些交易日"
            dates = pd.DatetimeIndex(pd.to_datetime(obj["date"]).unique())
        elif str(m["kind"] or "single") == "static":
            # static 没有日期轴（`obj.index` 只是 RangeIndex），
            # 拿它转日期会得到 1970-01-01 从而报出「同月多行 5578 行」这种假问题。
            # 它本来就不参与缺口检查（行数由 refresh_metadata 保证）。
            continue
        else:
            dates = pd.DatetimeIndex(obj.index)

        freq = str(m["freq"] or "D")
        market = str(m["market"] or "CN")
        try:
            # `max_age_days` 不传：SPARSE 表按 `SPARSE_MAX_AGE` 的表级配置判过时，
            # 其余频率本来就不用它（洞/尾部各有各的算法）。
            gaps = find_gaps(name, today=today, path=path)
        except Exception as e:  # noqa: BLE001
            # **检查本身没跑成**，不是"数据有问题" → 标 `check_failed`。
            # 混进 issues 会让"17 张表全报日历失败"看起来像 17 条普通问题。
            print(f"[check] {name}：日历失败（检查没跑成）{type(e).__name__}: {e}",
                  file=sys.stderr)
            rows.append({"name": name, "freq": freq, "market": market,
                         "issues": f"日历失败 {type(e).__name__}: {e}",
                         "status": "check_failed"})
            continue

        issues: list[str] = []
        # ⓪ 脏数据：窗口内出现了非交易日（守卫只管"写入前"，已入库的它不管）
        if gaps.get("non_trading"):
            nt = gaps["non_trading"]
            sample = "、".join(nt[:5])
            more = f" 等 {len(nt)} 天" if len(nt) > 5 else ""
            issues.append(f"非交易日数据 {len(nt)} 天（{sample}{more}）")
        # ① 尾部：最新 < 应到（**不套 lag_days**——宽限是 freshness 的事）
        if gaps["stale"]:
            tail = (f"最新停在 {gaps['stale']}" +
                    (f"，应到 {gaps['expected_latest']}" if gaps["expected_latest"] else ""))
            if freq == "SPARSE":
                tail += f"，超过 {SPARSE_MAX_AGE.get(name, SPARSE_MAX_AGE_DEFAULT)} 天未更新"
            issues.append(tail)
        # ② 区间内的洞：去掉已登记的（ack）
        missing = unacked(gaps["missing"], ack_map.get(name, set()), freq)
        recent = [d for d in missing if d >= cutoff]
        old = len(missing) - len(recent)
        # ③ 低频表的"同月多行"（重复，不是缺口）
        per = _PERIOD.get(freq.upper())
        if per and len(dates):
            counts = pd.Series(pd.DatetimeIndex(sorted(dates)).to_period(per)).value_counts()
            dup = counts[counts > 1].sort_index()
            if len(dup):
                issues.append(f"{_DUP_LABEL[per]}多行 {len(dup)} 期"
                              f"（最多 {int(dup.max())} 行，首见 {dup.index[0]}）")
        if recent:
            sample = ", ".join(recent[:5])
            more = f" … 共 {len(recent)} 天" if len(recent) > 5 else ""
            issues.append(f"近期缺 {len(recent)} 天（{sample}{more}）")
        if old:
            issues.append(f"历史缺口 {old} 天")
        if isinstance(obj, pd.Series) and obj.isna().any():
            issues.append(f"空值 {int(obj.isna().sum())}")
        if issues:
            # 手工导入表（WGC 月报/季报）的提示要**可执行**：
            # "已 48 天未更新" 只说明现象，用户还得去翻代码才知道怎么补。
            from datahub.fin.intake.registry import hint_for

            hint = hint_for(name)
            if hint:
                issues.append(hint)
            # 只有"非交易日脏数据"时给 `warning`（脏数据该显眼，但不该让整个检查 fail）；
            # 还缺数/停更的，仍然算 `data`。
            only_dirty = (gaps.get("non_trading") and not gaps["missing"]
                          and not gaps["stale"] and len(issues) == 1)
            rows.append({"name": name, "freq": freq, "market": market,
                         "n": len(obj), "issues": "；".join(issues),
                         "status": "warning" if only_dirty else "data"})
    _announce_frozen(frozen, skipped_frozen)
    df = pd.DataFrame(rows)
    if len(df):
        # `status`：`data` = 数据真有问题；`check_failed` = 检查本身没跑成。
        # 两者都不该被静默，但排查方向完全不同——别混成一种。
        if "status" not in df.columns:
            df["status"] = "data"
        df["status"] = df["status"].fillna("data")
    return df


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--ack", help="登记已知缺口：表名:日期[,日期…]")
    ap.add_argument("--reason", default="")
    a = ap.parse_args()
    if a.ack:
        name, _, dates = a.ack.partition(":")
        n = ack(name.strip(), [d.strip() for d in dates.split(",") if d.strip()], a.reason)
        print(f"已登记 {n} 条")
    df = run()
    print(f"\n问题表数 {len(df)}")
    print(df.to_string(index=False) if len(df) else "全部通过")

#: 本进程里"跳过冻结表"的通知只打一次（每次调用都打会淹掉真正的告警）
_FROZEN_ANNOUNCED = False


def _frozen_tables() -> set[str]:
    """**有意停更**的表：所有源都标了 `frozen=True`。

    判据是 `Source.frozen`（**有意停更**），不是"有没有 enabled 的源"：
    `enabled=False` 也可能只是**手动节奏**（`shares_history` 季度跑、`adj_factor` 按需回填），
    那些表**必须继续被检查**——否则源悄悄停了没人知道。
    """
    from datahub.fin.sources import SOURCES

    by_table: dict[str, list] = {}
    for src in SOURCES:
        for t in str(src.table).split("|"):
            by_table.setdefault(t, []).append(src)
    return {t for t, srcs in by_table.items() if srcs and all(x.frozen for x in srcs)}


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

    语义与原 causual 实现逐条一致（搬过来时没改口径）：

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


def freshness(tables=None, *, today: str | pd.Timestamp | None = None,
              path: Path | None = None) -> list[dict]:
    """每张表一行：**是否过期（stale）** 与 **是否超出宽限（overdue）**。

    两个布尔量是**不同的事**，不要合成一个：

    | stale | overdue | 含义 | 该做什么 |
    |---|---|---|---|
    | False | False | 已是最新 | 无 |
    | True  | False | **不可抗力**：源还没发布，仍在 `lag_days` 宽限内 | 等，**不用报警** |
    | True  | True  | **忘记更新**：宽限**已过**（严格大于截止日）还没到 | 报警 / 查管线 |

    原 causual 实现的写法是 `if today < expect + lag: continue` ——
    **"宽限内"那一支被直接吞掉了**，于是上层只看到"过期表"，
    分不清"源还没发"和"我们忘了跑"。这里把它显式化成 `overdue`。

    返回值每行：`table / freq / expect / actual / lag_days / stale / overdue /
    days_behind / text`。`freq` 必须带——下游（如月频卡的归档月）靠它筛
    `freq in ("M","Q")`，不要再去维护一份手写清单。

    - `tables=None` → `metadata` 里全部表
    - 表名不在 `metadata` 里 → **打印告警**（清单漂移 = 监控失效，2026-11 踩过）
    - `static` / `eav`（没有日期轴）→ 跳过
    - `today` 可指定（测试用固定日期，不依赖真实今天）
    """
    from datahub.fin.read import kind_of

    con = _conn(path)
    try:
        meta = pd.read_sql("SELECT name, freq, lag_days, end_date, kind FROM metadata", con)
    finally:
        con.close()
    if meta is None or not len(meta):
        return []
    now = pd.Timestamp(today).normalize() if today is not None else pd.Timestamp.today().normalize()
    idx = meta.set_index("name")
    names = list(tables) if tables is not None else [str(n) for n in idx.index]

    frozen = _frozen_tables()
    skipped_frozen: list[str] = []
    out: list[dict] = []
    for t in names:
        if t not in idx.index:
            print(f"[新鲜度] 监控清单里的 {t!r} 不在 metadata 里（改名/删表了？"
                  f"这张表的新鲜度没人看）", file=sys.stderr)
            continue
        # 冻结表（有意停更）不参与新鲜度：报了只会误导
        if t in frozen:
            skipped_frozen.append(t)
            continue
        # static / eav 没有日期轴：不是"过期"，是"没有期"这个维度
        if str(idx.loc[t].get("kind") or "") in ("static", "eav"):
            continue
        row = idx.loc[t]
        freq = str(row.get("freq") or "D")
        lag = int(row.get("lag_days") or 0)
        expect = _period_end(freq, now)
        if expect is None:                      # W / SPARSE：有意不判
            continue
        actual_s = row.get("end_date")
        if not actual_s:
            continue
        actual = pd.Timestamp(str(actual_s))
        stale = bool(actual < expect)
        # 宽限：**严格大于**才算"该到了"。
        # `expect + lag` 那天是**发布截止日**——数据可能当天收盘后才进库，
        # 把截止日当天算 overdue，会在"数据其实已经到了、只是还没抓"时误报；
        # 多宽限一天更稳（发布日晚入算正常）。
        overdue = bool(stale and now > expect + pd.Timedelta(days=lag))
        behind = max(0, (expect - actual).days)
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
    """**运维视角**的数据健康清单：每张受监控表一行，**不静默跳过任何一类**。

    与 `freshness()` 的分工：那个服务因果卡（字段与输出保持不变，`W`/`SPARSE`/空表按原样跳过）；
    这个给运维判"该不该报、报几级"，把之前被静默跳过的情形都明确成一行。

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
    from datahub.fin.read import kind_of  # noqa: F401  （保留给调用方一致性）

    con = _conn(path)
    try:
        meta = pd.read_sql(
            "SELECT name, freq, lag_days, end_date, kind FROM metadata", con)
    finally:
        con.close()
    raw_now = _as_now(today)               # 带时区、**保留时刻**（收盘边界要用）
    now = raw_now.tz_localize(None).normalize()
    idx = meta.set_index("name") if meta is not None and len(meta) else pd.DataFrame()

    frozen = _frozen_tables()
    # 源的分组：有启用源的算 auto；只有不启用源（且非 frozen）的算 on_demand
    auto: set[str] = set()
    on_demand: set[str] = set()
    from datahub.fin.sources import SOURCES

    for src in SOURCES:
        for t in str(src.table).split("|"):
            (auto if src.enabled else on_demand).add(t)
    on_demand -= auto
    on_demand -= frozen

    manual: dict[str, str] = {}
    try:
        from datahub.fin.intake.registry import TABLE_TO_KEY, hint_for  # noqa: F401

        for t in TABLE_TO_KEY:
            try:
                manual[t] = hint_for(t) or ""
            except Exception:  # noqa: BLE001
                manual[t] = ""
    except Exception:  # noqa: BLE001
        pass

    # 监控范围 = metadata 表 ∪ 手工导入表 ∪ **源注册表里出现的所有表**。
    # 只按 metadata 遍历的话，"源登记了但表没建/元数据丢了"会被完全漏掉——
    # 那正是最该报的情形（抓取会失败、检查也没有它）。
    names = sorted(set(str(n) for n in idx.index) | set(manual) | auto | on_demand | frozen)
    out: list[dict] = []
    for name in names:
        row = idx.loc[name] if name in idx.index else None
        kind = str(row.get("kind") or "") if row is not None else ""
        freq = str(row.get("freq") or "") if row is not None else ""
        lag = int(row.get("lag_days") or 0) if row is not None else 0
        actual_s = str(row.get("end_date") or "") if row is not None else ""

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
            expect = _week_end(now) if freq == "W" else _period_end(freq, now)
            if expect is None:
                item["text"] = f"{name} 的频率 {freq!r} 没有'该有'的定义"
                out.append(item)
                continue
            behind = max(0, (expect - actual).days)
            stale = bool(actual < expect)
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
                from shared.utils.trading_calendar import last_closed_trading_day, trading_days

                # 必须用**未归一化**的 now：归一化会把 16:00 变成 00:00，
                # 于是"当天未收盘"→ 退回上一交易日，少算一天。
                last_closed = pd.Timestamp(last_closed_trading_day(raw_now))
                if last_closed < actual:
                    bdays = 0
                else:
                    bdays = len(trading_days(
                        str((actual + pd.Timedelta(days=1)).date()),
                        str(last_closed.date())))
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


#: **SPARSE 表的"最久多久算过时"**（天）。SPARSE 没有"周期缺口"概念，
#: 只剩这一个判断；不写在这里就等于"没人管它会不会停"（`shibor3m` 的教训）。
#: `shares_history`（股本变动）：源是巨潮，正常季度内有新增；180 天没动静一定是源坏了。
SPARSE_MAX_AGE: dict[str, int] = {
    "shares_history": 180,
}
#: 没登记的 SPARSE 表用的兜底值
SPARSE_MAX_AGE_DEFAULT = 90

#: 各频率默认扫多长（**不是一刀切**）：D 扫 60 个交易日（约 3 个月，够抓到
#: "漏更一周"这类问题）；W 26 周、M 24 月、Q 8 季、Y 5 年——低频表一年才几个点，
#: 扫短了等于没扫。
_LOOKBACK: dict[str, int] = {
    "D": 60, "W": 26, "M": 24, "Q": 8, "Y": 5, "SPARSE": 24,
}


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


def _non_trading_dates(have: set[str], start: str, end: str, market: str) -> list[str]:
    """窗口内**存在但不是交易日**的日期（脏数据）。

    **守卫只在"写入前"拦，已入库的脏数据它不清、也报不出来**，所以要这条事后检查。

    **只对 `market=CN` 的 `D` 表调用**，两条理由：

    - 美股 / 全球序列**本来就有非交易日数据**：`fed_rate`（FRED DFF）每个日历日都有值、
      FRED 在美股假日（如 Labor Day）照发、`world_tension` 是新闻指数（周末也有分数）
      → 查了全是误报；
    - `W/M/Q/Y` 的数据日期是**周期末日**，落在周末是正常的（`cpi_yoy` 有月末是周六的、
      `gold_cot_net_long` 是周线且日期全在周日）。

    ⚠️ 判定必须用 `is_trading_day()`（走交易所日历）：A 股有**调休开市**（周末上班）、
    也有**节假日休市**（工作日关门），`weekday() < 5` 是错的。
    """
    mkt = market if market != "NONE" else "CN"
    return sorted(d for d in have
                  if start <= d <= end and not is_trading_day(d, mkt))


def _has_date(con, table: str, day: str) -> bool:
    """表里有没有这一天的行（走 `idx_<表>_date` 的 seek，不扫全表）。"""
    return con.execute(f'SELECT 1 FROM "{table}" WHERE date = ? LIMIT 1',
                       (day,)).fetchone() is not None


def find_gaps(table: str, *, lookback: int | None = None,
              max_age_days: int | None = None,
              today: str | pd.Timestamp | None = None,
              path: Path | None = None) -> dict:
    """`table` 的**原始缺口事实**：区间内的洞 + 尾部是否过期 + 非交易日脏数据。

    返回 `{"table", "freq", "missing", "stale", "expected_latest", "non_trading"}`。

    三条语义（都刻意如此）：

    1. **不吃 `lag_days`**。宽限（"源还没发布"）是 `freshness` 的语义，不是"数据缺"。
       这里只报事实，调用方自己套宽限——否则就是第二个 `freshness`，两套定义必然打架。
    2. **按频率判"该有哪些期"**：`D` = 每个交易日（`shared` 的日历）；
       `W/M/Q/Y` = 每个周期末，所以月表在月中不会被误报。
    3. **SPARSE / eav 没有"洞"的概念**，`missing` 恒为 `[]`，只报 `stale`。

    ⚠️ **性能**：只按"候选日期"逐个 seek（走 `idx_<表>_date`），**不许扫全表日期**。
    `stock_daily` 1040 万行，`SELECT DISTINCT date` 会让 `check.run()` 从 40 秒变 141 秒。
    """
    from datahub.fin.read import kind_of

    con = _conn(path)
    try:
        row = con.execute("SELECT freq, market FROM metadata WHERE name=?",
                          (table,)).fetchone()
    finally:
        con.close()
    freq = str((row["freq"] if row else "") or "D").upper()
    market = str((row["market"] if row else "") or "CN")
    kind = kind_of(table, path)
    mkt = market if market != "NONE" else "CN"

    # `today` 可指定：**否则这个函数的结果随真实日期变**，测试只能靠"今天恰好是什么"，
    # 否则结论随真实日期漂、测试一天红一次。
    now = _as_now(today)
    end = last_closed_trading_day(now, mkt)

    out: dict = {"table": table, "freq": freq, "missing": [],
                 "stale": None, "expected_latest": "", "non_trading": []}

    con = _conn(path)
    try:
        bounds = con.execute(f'SELECT MIN(date), MAX(date) FROM "{table}"').fetchone()
        latest_any = str(bounds[1])[:10] if bounds and bounds[1] else None

        # ---- SPARSE / eav：没有"周期"概念，只报"最久多久没更新" ----
        if kind == "eav" or freq == "SPARSE":
            age_limit = int(max_age_days if max_age_days is not None
                            else SPARSE_MAX_AGE.get(table, SPARSE_MAX_AGE_DEFAULT))
            if latest_any is not None and (
                    now.date() - pd.Timestamp(latest_any).date()).days > age_limit:
                out["stale"] = latest_any
            return out

        # ---- 窗口：按 freq 往前推，表首日之前不算缺口 ----
        n = int(lookback if lookback is not None else _LOOKBACK.get(freq, 20))
        span_days = (n * 2 if freq == "D"
                     else {"W": n * 9, "M": n * 32, "Q": n * 95, "Y": n * 370}.get(freq, 60))
        start = str((pd.Timestamp(end) - pd.Timedelta(days=span_days)).date())
        first_any = str(bounds[0])[:10] if bounds and bounds[0] else None
        if first_any and first_any > start:
            start = first_any

        if freq == "D":
            expected = [str(d.date()) for d in expected_periods("D", mkt, start, end)]
            expected = expected[-n:] if len(expected) > n else expected
            out["expected_latest"] = expected[-1] if expected else end
            out["missing"] = [d for d in expected if not _has_date(con, table, d)]
            # 脏数据：窗口内**不是交易日**的那些日期里，表里居然有行
            if str(market).upper() in ("CN", "SSE", "SZSE") and expected:
                need = set(expected)
                # 候选区间必须与 `expected` **同一窗口**（expected 已截到后 n 个交易日）
                cal = pd.date_range(expected[0], expected[-1]).strftime("%Y-%m-%d")
                out["non_trading"] = [d for d in cal
                                      if d not in need and _has_date(con, table, d)]
            if latest_any and latest_any < out["expected_latest"]:
                out["stale"] = latest_any
            return out

        # ---- W/M/Q/Y：**按周期**比（数据日期是披露日/月末，逐日比会整月误报）----
        per = {"W": "W", "M": "M", "Q": "Q", "Y": "Y"}[freq]
        last_ok_p = (pd.Timestamp(end).to_period(per) - 1) if freq != "W" \
            else pd.Timestamp(end).to_period(per)
        window_p = pd.period_range(pd.Timestamp(start).to_period(per), last_ok_p, freq=per)
        window_p = window_p[-n:] if len(window_p) > n else window_p
        period_ends = [str(p.end_time.date()) for p in window_p]
        out["expected_latest"] = period_ends[-1] if period_ends else ""
        # 一期算"有"，只要该期**任意一天**有行：用 `date >= 期初 AND date <= 期末`
        have_p: set = set()
        for p_ in window_p:
            lo = str(p_.start_time.date())
            hi = str(p_.end_time.date())
            if con.execute(f'SELECT 1 FROM "{table}" WHERE date >= ? AND date <= ? LIMIT 1',
                           (lo, hi)).fetchone() is not None:
                have_p.add(p_)
        out["missing"] = [str(p.end_time.date()) for p in window_p if p not in have_p]
        if latest_any and period_ends:
            if pd.Timestamp(latest_any).to_period(per) < last_ok_p:
                out["stale"] = latest_any
        return out
    finally:
        con.close()


def _period_of(day: str, freq: str) -> object:
    """一个日期属于哪个"期"（`M`/`Q`/`Y`），`D` 原样返回日期字符串。"""
    if freq in ("M", "Q", "Y"):
        return pd.Timestamp(day).to_period({"M": "M", "Q": "Q", "Y": "Y"}[freq])
    return day


def unacked(missing: list[str], acked: set[str], freq: str) -> list[str]:
    """从缺口里**去掉已登记的**（`missing` 表 ack）。

    `D` 按日比；`M`/`Q`/`Y` **按周期**比——低频表"月初一行 + 月末一行"是重复，
    按天比会把整月算成缺口（`m1/m2/total_*` 的「53 天缺口」就是这么误报的）。
    """
    if not missing:
        return []
    f = freq.upper()
    if f in ("M", "Q", "Y"):
        acked_p = {_period_of(a, f) for a in acked}
        return [d for d in missing if _period_of(d, f) not in acked_p]
    return [d for d in missing if d not in acked]


