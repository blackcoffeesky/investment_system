"""扫描缺口、非交易日数据、重复周期和 EAV 完整性。"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import cast

import pandas as pd

from datahub.core.conn import connect, connection
from datahub.core.schema import EAV_TABLES, REPORT_INTERNAL_TABLES, REPORT_TABLES, legacy_reports
from datahub.check.acknowledgements import _confirmed_dates, unacked
from datahub.check.coverage import (
    SPARSE_MAX_AGE,
    SPARSE_MAX_AGE_DEFAULT,
    _announce_frozen,
    _as_now,
    _frozen_tables,
)
from shared.utils.trading_calendar import expected_periods, last_closed_trading_day


_PERIOD = {"M": "M", "Q": "Q", "Y": "Y"}
_DUP_LABEL = {"M": "同月", "Q": "同季", "Y": "同年"}


def _eav_expected_period(today: "pd.Timestamp | None" = None) -> str:
    """最近一期已披露完成的报告期为上一季度。"""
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
    from datahub.core.conn import database_path

    with connection(path, timeout=5.0, readonly=True) as con:
        report_rows = _research_checks(con, database_path(path))
        meta = cast(pd.DataFrame, pd.read_sql("SELECT * FROM metadata", con))
        meta = meta.loc[~meta["name"].isin((*REPORT_INTERNAL_TABLES, *REPORT_TABLES))]
        acked = _confirmed_dates(con)

    ack_map: dict[str, set[str]] = {}
    for r in acked.to_dict("records"):
        ack_map.setdefault(str(r["name"]), set()).add(str(r["date"]))

    from datahub.core.read import read

    _today = _as_now(today).normalize()
    cutoff = str((_today - pd.Timedelta(days=recent_days)).date())
    # **有意冻结的表**（`Source.frozen=True`）不参与 check：它们不是"忘了跑"，
    # 报出来只会和 `freshness` 的结论互相打脸。过滤**必须在**，别删。
    frozen = _frozen_tables()
    skipped_frozen: list[str] = []
    rows = report_rows
    for m in meta.to_dict("records"):
        name = m["name"]
        # EAV 登记优先于 metadata.kind。
        spec = EAV_TABLES.get(name)
        if spec is not None or str(m["kind"] or "") == "eav":
            if not spec:
                rows.append({"name": name, "freq": "EAV",
                             "issues": "eav 表没在 schema.EAV_TABLES 里登记"})
                continue
            con2 = connect(path, timeout=5.0, readonly=True)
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
            obj = read(name, path=path)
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
            from datahub.registration import hint_for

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


#: 各频率默认扫多长（**不是一刀切**）：D 扫 60 个交易日（约 3 个月，够抓到
#: "漏更一周"这类问题）；W 26 周、M 24 月、Q 8 季、Y 5 年——低频表一年才几个点，
#: 扫短了等于没扫。
_LOOKBACK: dict[str, int] = {
    "D": 60, "W": 26, "M": 24, "Q": 8, "Y": 5, "SPARSE": 24,
}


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
    """
    from datahub.core.read import kind_of

    con = connect(path, timeout=5.0, readonly=True)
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

    con = connect(path, timeout=5.0, readonly=True)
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


def _research_checks(con, db: Path) -> list[dict]:
    from datahub.core.read import report_original_status
    from datahub.sources.crawlers.eastmoney import original_directory

    if legacy_reports(con) or not con.execute(
        "SELECT 1 FROM sqlite_master WHERE name='report_original'"
    ).fetchone():
        return []
    output = []
    directory = original_directory(db)
    for digest, parsed in con.execute("""
        SELECT o.sha256, EXISTS(SELECT 1 FROM report_page p WHERE p.sha256=o.sha256)
        FROM report_original o
    """):
        artifact = report_original_status(db, directory, digest)
        if artifact is None:
            continue
        state = artifact["status"]
        if state == "available":
            state = "complete" if parsed else "unparsed"
        if state == "complete":
            continue
        output.append({"name": "report_original", "sha256": digest, "freq": "SPARSE",
                       "issues": state, "document_state": state,
                       "status": "warning" if state in ("pending", "unparsed") else "data"})
    invalid = con.execute("""
        SELECT p.sha256, p.parser_id, p.parser_version FROM report_page p
        LEFT JOIN report_original o USING(sha256)
        GROUP BY p.sha256, p.parser_id, p.parser_version
        HAVING COUNT(o.sha256) != COUNT(*) OR min(p.page_number) != 1
            OR max(p.page_number) != count(*) OR min(p.page_count) != count(*)
            OR max(p.page_count) != count(*)
            OR SUM(p.status NOT IN ('text', 'no_text')) != 0
    """)
    for digest, parser, version in invalid:
        output.append({"name": "report_page", "sha256": digest, "freq": "SPARSE",
                       "issues": f"解析版本不完整或原件未登记：{parser}/{version}",
                       "document_state": "invalid_version", "status": "data"})
    return output
