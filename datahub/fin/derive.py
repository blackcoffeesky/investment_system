"""派生数据：由库里已有的原始表现算，**不落表**。

目前只有一件：市场宽度。

    from datahub.fin.derive import breadth
    df = breadth("2026-01-01", "2026-11-10")   # index=date，列见下

返回列：`adv / dec / flat / limit_up / limit_down / total`。

口径（最容易各算各的地方，写死在这里）
----------------------------------------
1. **涨 / 跌 / 平**：当日收盘 vs **该股上一个有成交的交易日**收盘。
   `close > prev` 算涨，`<` 算跌，`==` 算平。
   停牌期间没有记录，所以"上一个有成交的交易日"就是除权/复权都该对的那个基准
   （交易所的涨跌幅基准也是这么滚的，不因停牌重置）。
2. **停牌**：当日 `stock_daily` 里没有该 code 的行 = 停牌，**不计入**任何一列。
3. **只统计当日有成交的股票**（`volume > 0`）。
4. **涨停 / 跌停阈值按板块分档**（`>=` / `<=`，单位 %）：

   | 板块 | 判定方式 | 阈值 |
   |---|---|---|
   | ST | `company.name` 含 `ST` | ±4.8 |
   | 创业板 / 科创板 | `sz300` `sz301` `sh688` `sh689` | ±19.8 |
   | 北交所 | `bj` 前缀（含 920xxx / 8xx / 4xx） | ±29.8 |
   | 其余（`sh600/601/603/605`、`sz000/001/002/003`…） | 兜底 | ±9.8 |

   ⚠️ 全库 code 一律带市场前缀（`sh/sz/bj`，含 `stock_daily`），
   北交所一律靠 `bj` 判——不要用"8xx/4xx 号码段"，920xxx 也是北交所。

   ST 判定**优先级最高**（先按板给阈值，再被 ST 覆盖）。
5. `limit_up` / `limit_down` 是 `adv` / `dec` 的**子集**，不再单独加减。

已知偏差（本轮刻意不处理，写清楚免得被当成 bug）
--------------------------------------------------
- **除权日**：`stock_daily` 是**未复权**价，除权当天 `close/prev-1` 会算成大跌，
  而交易所的"涨跌幅"是按除权后基准算的。要精确，得先用 `adj_factor` 把前收还原。
  影响集中在 6~7 月分红季，量级是"几十只"。
- **ST 是当前快照**：`company` 只有现在的名字，历史某天是不是 ST 无从得知。
  另外创业板/科创板的 ST 实际是 ±20%，这里按本轮定下的口径统一按 ±4.8 处理。
- **`total` ≥ `adv+dec+flat`**：新股上市首日（或区间首日）没有前收，
  能算进 `total` 但分不出涨跌平。差额就是"无前收"的家数。
- **区间起点**：传了 `start` 时内部会多取 40 天来算前收，`start` 当天不会因为
  "前收缺失"而少算。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Callable, Literal, cast

import numpy as np
from bisect import bisect_right
import pandas as pd

from datahub import DB_PATH
from datahub.core.conn import connection

# 算前收要多取的日历天数。
# **不是"长假够用"那种 40 天**：停牌可能长达数月（重组/立案），窗口起点那天如果某只
# 股票上一次成交在 40 天之前，全量能算出前收、窗口版算不出 → adv/dec 差几只。
# 40 天回看时 `breadth(2025)` 与 `breadth().loc["2025"]` 有 0.82% 的格子不同；
# 400 天（≈1 年 + 余量）后归零。再长的停牌属于极少数，接受为残差。
_LOOKBACK_DAYS = 400

# 板块阈值：按**带前缀的 code** 判定（全库统一 `sh/sz/bj` 前缀），ST 最后覆盖
_LIMIT_MAIN = 9.8
_LIMIT_GROWTH = 19.8        # 创业板 sz300/sz301、科创板 sh688/sh689
_LIMIT_BJ = 29.8            # 北交所：一律 bj 前缀（含 920xxx / 8xx / 4xx）
_LIMIT_ST = 4.8

_GROWTH_PREFIX = ("sz300", "sz301", "sh688", "sh689")

_COLUMNS = ["adv", "dec", "flat", "limit_up", "limit_down", "total"]


def _conn(path: Path | None = None) -> sqlite3.Connection:
    p = Path(path or DB_PATH)
    if not p.exists():
        raise FileNotFoundError(f"没有 datahub 数据库：{p}")
    return sqlite3.connect(str(p), timeout=60)


def _st_codes(path: Path | None = None) -> set[str]:
    """`company.name` 含 ST 的代码集合（带前缀，与 stock_daily 同格式）。"""
    try:
        with _conn(path) as con:
            d = pd.read_sql("SELECT code, name FROM company", con)
    except Exception:  # noqa: BLE001
        return set()
    if d.empty:
        return set()
    name = d["name"].fillna("").astype(str)
    return set(d["code"].astype(str)[name.str.contains("ST")])


def _limit_thresholds(codes: pd.Series, st: set[str]) -> np.ndarray:
    """每股一个涨停阈值（跌停取相反数）。ST 优先于板块。

    全部按**带前缀**的 code 判：北交所看 `bj` 前缀（比"8xx/4xx"的号码段可靠，
    920xxx 也是 bj），创业板/科创板看 `sz300/sz301/sh688/sh689`。
    """
    thr = np.full(len(codes), float(_LIMIT_MAIN))
    thr[codes.str.startswith(_GROWTH_PREFIX).to_numpy()] = _LIMIT_GROWTH
    thr[codes.str.startswith("bj").to_numpy()] = _LIMIT_BJ
    if st:
        thr[codes.isin(st).to_numpy()] = _LIMIT_ST
    return thr


def _load_daily(start: str | None, end: str | None,
                path: Path | None = None) -> pd.DataFrame:
    """读 stock_daily 的 (code, date, close, volume)。

    按 `(code, date)` 排序——正好走主键索引，不用额外排序；
    `start` 会往前多取 `_LOOKBACK_DAYS` 天，供算前收用。
    """
    cond, args = [], []
    if end:
        cond.append("date <= ?")
        args.append(str(end))
    if start:
        lo = (pd.Timestamp(start) - pd.Timedelta(days=_LOOKBACK_DAYS)).date()
        cond.append("date >= ?")
        args.append(str(lo))
    where = (" WHERE " + " AND ".join(cond)) if cond else ""
    sql = (f"SELECT code, date, close, volume FROM stock_daily{where} "
           f"ORDER BY code, date")
    with _conn(path) as con:
        return pd.read_sql(sql, con, params=args)


def breadth(start: str | None = None, end: str | None = None, *,
            path: Path | None = None) -> pd.DataFrame:
    """市场宽度：按日聚合 `stock_daily`。返回 index=date，列 `_COLUMNS`。

    `start` / `end` 是**结果区间**（闭区间）；内部按 `_LOOKBACK_DAYS` 往前多取
    算前收，**算完再切回** `[start, end]`。所以
    `breadth(start, end)` 恒等于 `breadth()` 再 `.loc[start:end]`（窗口不变量）。

    ⚠️ **`_LOOKBACK_DAYS = 400` 不是为了分位数，是为了停牌**：
    本函数没有任何滚动统计（不分位、不均值），多取的那段**只用来算"前一个交易日
    收盘"**。而停牌可能长达数月——停牌超过 40 天的股票，在窗口起点处拿不到前收
    （`has_prev=False`），于是它算进 `total` 却进不了 `adv/dec`；全量版能算出前收，
    两边就对不上。实测 40 天时 `breadth(2025)` 与全量切片有 **0.82%** 的格子不同，
    400 天才归零。**别把它"优化"成 40 天，也别以为它和滚动窗口有关。**

    这是**派生量**：不建表、不注册成 Source，每次现算（口径见模块 docstring）。
    消费方从 `DataPort.series_map(["breadth"], start=..., end=...)` 取，
    形态和普通表完全一样。
    """
    df = _load_daily(start, end, path)
    if df.empty:
        return pd.DataFrame(columns=_COLUMNS, index=pd.DatetimeIndex([], name="date"))

    # SQL 已按 (code, date) 排序，shift(1) 就是该股上一个有成交的交易日收盘
    prev = df.groupby("code", sort=False)["close"].shift(1)

    tradable = df["volume"].fillna(0) > 0
    has_prev = prev.notna()
    pct = (df["close"] / prev - 1.0) * 100.0

    keep = tradable
    if start:
        keep = keep & (df["date"] >= str(start))
    if end:
        keep = keep & (df["date"] <= str(end))

    sub = df.loc[keep]
    if sub.empty:
        return pd.DataFrame(columns=_COLUMNS, index=pd.DatetimeIndex([], name="date"))

    p = pct.loc[keep]
    hp = has_prev.loc[keep]
    thr = _limit_thresholds(sub["code"], _st_codes(path))

    flags = pd.DataFrame({
        "adv": (hp & (p > 0)).to_numpy(),
        "dec": (hp & (p < 0)).to_numpy(),
        "flat": (hp & (p == 0)).to_numpy(),
        "limit_up": (hp & (p >= thr)).to_numpy(),
        "limit_down": (hp & (p <= -thr)).to_numpy(),
        "total": np.ones(len(sub), dtype=bool),
        "date": sub["date"].to_numpy(),
    })
    out = flags.groupby("date", sort=True)[_COLUMNS].sum().astype(int)
    out.index = pd.DatetimeIndex(pd.to_datetime(out.index), name="date")
    return cast(pd.DataFrame, out)


# ======================================================================
# 股息率
# ======================================================================
_YIELD_COLUMNS = ["yield_mcap_weighted", "yield_median", "n_stocks"]
_HISTORICAL_YIELD_DTYPES = {
    "year": "int64",
    "yield_mcap_weighted": "float64",
    "yield_median": "float64",
    "n_stocks": "int64",
    "calculation_end": "datetime64[ns]",
    "is_partial": "bool",
    "n_priced": "int64",
    "n_with_shares": "int64",
    "n_missing_shares": "int64",
}


_VALID_CLOSE = "typeof(p.close) IN ('real', 'integer') AND p.close > 0 AND p.close <= ?"
_MARKET_CAP_COLUMNS = ["code", "price_date", "close", "shares_date", "shares", "mcap"]


def _cutoff_date(asof: str) -> date:
    try:
        cutoff = date.fromisoformat(asof)
    except ValueError as exc:
        raise ValueError("asof 必须为有效的 YYYY-MM-DD 日期") from exc
    if cutoff.isoformat() != asof:
        raise ValueError("asof 必须为有效的 YYYY-MM-DD 日期")
    return cutoff


def _annual_closes(con: sqlite3.Connection, asof: date | None = None) -> pd.DataFrame:
    """每只股票各自然年的最后一条收盘记录。"""
    # 让 SQLite 按 (code, date) 主键顺序分组，避免先按日期索引筛选再排序。
    con.execute("DROP TABLE IF EXISTS temp._ye")
    con.execute("CREATE TEMP TABLE _ye(code TEXT, y TEXT, d TEXT, PRIMARY KEY(code, y))")
    where, args = "", ()
    if asof is not None:
        # 典型截止日覆盖大部分历史。提示 SQLite 优先扫描可直接读取 code/date 的索引。
        where = "WHERE likelihood(date <= ?, 0.99) "
        args = (asof.isoformat(),)
    con.execute("INSERT INTO _ye(code, y, d) "
                "SELECT code, substr(date, 1, 4), MAX(date) FROM stock_daily "
                + where + "GROUP BY code, substr(date, 1, 4)", args)
    if asof is not None:
        # 只为各股票的年度候选向前找有效收盘，避免逐日查询 close。
        return cast(pd.DataFrame, pd.read_sql(
            "SELECT s.code AS code, CAST(y.y AS INTEGER) AS year, s.close AS close, "
            "       s.date AS asof_date FROM _ye y JOIN stock_daily s ON s.code = y.code "
            "AND s.date = (SELECT p.date FROM stock_daily p WHERE p.code = y.code "
            "AND p.date BETWEEN (y.y || '-01-01') AND y.d "
            f"AND {_VALID_CLOSE} "
            "ORDER BY p.date DESC LIMIT 1)", con, params=(float(np.finfo(float).max),)))
    return cast(pd.DataFrame, pd.read_sql(
        "SELECT s.code AS code, CAST(y.y AS INTEGER) AS year, s.close AS close, "
        "       s.date AS asof_date "
        "FROM stock_daily s JOIN _ye y ON s.code = y.code AND s.date = y.d", con))


def _positive_share_events(con: sqlite3.Connection, asof: date | None = None, *,
                           codes: list[str] | None = None) -> pd.DataFrame:
    """读取变动后总股本为正数的事件。"""
    sql = ("SELECT code, date, total_after FROM shares_history "
           "WHERE total_after IS NOT NULL AND total_after > 0")
    args: list[str | float] = []
    if asof is not None:
        sql += " AND date <= ? AND typeof(total_after) IN ('real', 'integer') AND total_after <= ?"
        args.extend((asof.isoformat(), float(np.finfo(float).max)))
    if codes:
        sql += " AND code IN (" + ",".join("?" for _ in codes) + ")"
        args.extend(codes)
    return cast(pd.DataFrame, pd.read_sql(sql, con, params=args))


def _asof_shares(px: pd.DataFrame, sh: pd.DataFrame, *, allow_future: bool = True) -> pd.DataFrame:
    """给每行 `(code, 年末日)` 取**该日之前（含）最后一笔**股本（as-of join）。

    为什么不用 `merge_asof(by=)`：它要求两边严格按 `(by, on)` 排序，pandas 在分组
    边界上会误判"未排序"直接抛 `ValueError`（同一份数据两种排序都能触发）。
    按代码 `searchsorted` 简单可靠，5,600 只 × 11 年 ≈ 6 万行只要约 0.3 秒。

    `allow_future` 启用时，第一笔事件之前以该股最早的股本记录兜底。
    """
    sh = sh.copy()
    if "shares" not in sh.columns:          # 调用方给的是原始 total_after
        sh["shares"] = pd.to_numeric(sh["total_after"], errors="coerce")
    sh["_d"] = pd.to_datetime(sh["date"], errors="coerce")
    sh = sh.dropna(subset=["_d", "shares"])
    px = px.copy()
    px["_d"] = pd.to_datetime(px["asof_date"], errors="coerce")
    px = px.dropna(subset=["_d"])

    by_code: dict[str, tuple[list, list]] = {}
    for c, g in sh.groupby("code", sort=False):
        g = g.sort_values("_d")
        by_code[str(c)] = (list(g["_d"]), list(g["shares"]))

    out: list[float] = []
    matched_dates: list[pd.Timestamp | None] = []
    for c, d in zip(px["code"], px["_d"]):
        pair = by_code.get(str(c))
        if not pair:
            out.append(float("nan"))
            matched_dates.append(None)
            continue
        dates, vals = pair
        k = bisect_right(dates, d)
        if k or allow_future:
            position = k - 1 if k else 0
            out.append(float(vals[position]))
            matched_dates.append(dates[position])
        else:
            out.append(float("nan"))
            matched_dates.append(None)
    px["shares"] = out
    px["shares_date"] = pd.to_datetime(matched_dates)
    return px.drop(columns=["_d"])


def _market_cap_at_closes(px: pd.DataFrame, sh: pd.DataFrame, *, allow_future: bool = True) -> pd.DataFrame:
    """为收盘记录补充观测日股本和市值。"""
    df = _asof_shares(px, sh, allow_future=allow_future)
    df["mcap"] = df["close"] * df["shares"]
    return df


def market_cap(*, asof: str, path: Path | None = None,
               codes: list[str] | None = None) -> pd.DataFrame:
    """返回截止当日的个股市值截面。价格和股本使用实际成交日匹配，市值单位为元。"""
    cutoff = _cutoff_date(asof)
    code_filter = " WHERE code IN (" + ",".join("?" for _ in codes) + ")" if codes else ""
    with connection(path, timeout=60.0, readonly=True) as con:
        con.execute("BEGIN")
        closes = pd.read_sql(
            "SELECT s.code, s.date AS asof_date, s.close "
            f"FROM (SELECT DISTINCT code FROM stock_daily{code_filter}) codes "
            "JOIN stock_daily s ON s.code = codes.code AND s.date = ("
            "SELECT p.date FROM stock_daily p WHERE p.code = codes.code AND p.date <= ? "
            f"AND {_VALID_CLOSE} ORDER BY p.date DESC LIMIT 1) ORDER BY s.code",
            con, params=(*codes, cutoff.isoformat(), float(np.finfo(float).max)) if codes
            else (cutoff.isoformat(), float(np.finfo(float).max)),
        )
        shares = _positive_share_events(con, cutoff, codes=codes)

    cap = _market_cap_at_closes(closes, shares, allow_future=False)
    cap["price_date"] = pd.to_datetime(cap["asof_date"])
    cap["close"] = cap["close"].astype(float)
    return cast(pd.DataFrame, cap.loc[:, _MARKET_CAP_COLUMNS])


def _market_cap_snapshot(*, end: str | None = None, start: str | None = None,
                         codes: list[str] | None = None, path: Path | None = None) -> pd.DataFrame:
    if end is None:
        raise ValueError("market_cap 截面必须指定 end（YYYY-MM-DD）")
    cutoff = _cutoff_date(end)
    if start is not None and _cutoff_date(start) != cutoff:
        raise ValueError("market_cap 仅支持单日截面，start 必须省略或等于 end")
    snapshot = market_cap(asof=end, path=path, codes=codes)
    return snapshot[["code", "mcap"]].assign(date=pd.Timestamp(cutoff))[["code", "date", "mcap"]]


def _annual_cash(ev: pd.DataFrame, closes: pd.DataFrame | None) -> pd.DataFrame:
    """汇总年度每股现金，显式历史模式下折算到所选收盘日。"""
    ev["year"] = pd.to_datetime(ev["date"]).dt.year
    ev["cash"] = pd.to_numeric(ev["dividend"], errors="coerce").fillna(0.0)
    ev["bonus"] = pd.to_numeric(ev["bonus"], errors="coerce").fillna(0.0)
    ev["one_plus_bonus"] = 1.0 + ev["bonus"]
    ev = ev.sort_values(["code", "year", "date"], ascending=[True, True, False])
    keys = ["code", "year"]
    # 从每年最后一笔事件向前累乘，将各笔现金归到年内最后一次送转后的股本。
    ev["factor"] = ev.groupby(keys, sort=False)["one_plus_bonus"].cumprod()
    ev["cash_end"] = ev["cash"] / ev["factor"].replace(0.0, np.nan)
    per = cast(pd.DataFrame, ev.groupby(keys, as_index=False).agg(cash=("cash_end", "sum")))
    if closes is not None:
        # 所选收盘后发生的送转尚未反映在价格和股本中，乘回这段因子。
        close_dates = ev.merge(closes[["code", "year", "asof_date"]], on=keys, how="inner")
        after_close = close_dates.loc[close_dates["date"] > close_dates["asof_date"]]
        ratio = after_close.groupby(keys, as_index=False).agg(ratio=("one_plus_bonus", "prod"))
        per = per.merge(ratio, on=keys, how="left")
        per["cash"] *= per.pop("ratio").fillna(1.0)
    return per


def dividend_yield(year: int | None = None, *, start: str | None = None,
                   end: str | None = None,
                   path: Path | None = None,
                   asof: str | None = None) -> pd.DataFrame:
    """全市场年度股息率，按自然年返回结果。

    默认返回三列。`yield_mcap_weighted` 是有收盘价和股本的股票合计现金分红
    除以合计市值，未分红股票照计市值。`yield_median` 是分红股股息率的中位数，
    `n_stocks` 是分红股数。两个股息率均以百分数表示。

    分红按除权日归年，送转调整限于当年。默认使用每只股票各年最后一条收盘，
    股本取截至收盘日的最近一期，所选收盘日早于该股首笔股本时用最早一期兜底。

    `asof` 为包含当日的 ISO 日期 `YYYY-MM-DD`。指定后，价格、分红和股本均只
    读取日期不晚于截止日的记录。各股各年选择最后一个有限正收盘价，股本取截至
    所选收盘日的最近有效记录。年度现金折算到所选收盘日的每股口径，无分红事件
    的股票现金计 0。缺股本时该股仍参与分红股中位数和计数，加权股息率按可得股本
    估算。全无有效股本时加权股息率为缺失值。

    指定 `asof` 后，`calculation_end` 为各年计算截止日，`is_partial` 标记未到
    年底的截止年。`n_priced`、`n_with_shares`、`n_missing_shares` 分别统计有效
    价格、匹配股本和缺股本的股票。表中的日期为记录的有效日期，公告日和修订时间
    缺少对应字段。价格样本存在幸存者偏差。

    `start` 和 `end` 按所属自然年筛选结果，`year` 可进一步指定单年。
    """
    cutoff = _cutoff_date(asof) if asof is not None else None
    con = _conn(path)
    try:
        px = _annual_closes(con, cutoff)
        event_sql = "SELECT code, date, dividend, bonus FROM adj_factor"
        if cutoff is None:
            ev = pd.read_sql(event_sql, con)
        else:
            ev = pd.read_sql(event_sql + " WHERE date <= ?", con, params=(cutoff.isoformat(),))
        sh = _positive_share_events(con, cutoff)
    finally:
        con.close()

    if cutoff is None and (px.empty or ev.empty or sh.empty):
        raise RuntimeError("股息率缺数据：需要 stock_daily + adj_factor + shares_history")

    per = _annual_cash(ev, px if cutoff is not None else None)
    df = _market_cap_at_closes(px, sh, allow_future=cutoff is None)
    df = df.merge(per, on=["code", "year"], how="left")
    df["cash"] = df["cash"].fillna(0.0)
    df["y"] = df["cash"] / df["close"] * 100.0

    rows: list[dict] = []
    for y, g0 in df.groupby("year", sort=True):
        g = cast(pd.DataFrame, g0)
        cash = cast(pd.Series, g["cash"])
        shares = cast(pd.Series, g["shares"])
        mcap = cast(pd.Series, g["mcap"])
        payers = g[g["cash"] > 0]
        w = float(mcap.sum())
        div_amt = float(cash.mul(shares).sum())
        row_year = int(str(y))
        row: dict = {
            "year": row_year,
            "yield_mcap_weighted": (div_amt / w * 100.0) if w else np.nan,
            "yield_median": (float(cast(pd.Series, payers["y"]).median())
                             if len(payers) else np.nan),
            "n_stocks": int(len(payers)),
        }
        if cutoff is not None:
            year_end = date(row_year, 12, 31)
            n_with_shares = int(shares.notna().sum())
            row.update(calculation_end=pd.Timestamp(min(cutoff, year_end)),
                       is_partial=cutoff < year_end, n_priced=len(g),
                       n_with_shares=n_with_shares, n_missing_shares=len(g) - n_with_shares)
        rows.append(row)
    if cutoff is None:
        res = cast(pd.DataFrame, pd.DataFrame(rows).set_index("year")[_YIELD_COLUMNS].round(4))
    else:
        res = pd.DataFrame(rows, columns=list(_HISTORICAL_YIELD_DTYPES))
        res = res.astype(_HISTORICAL_YIELD_DTYPES).set_index("year")
        res = res.round({"yield_mcap_weighted": 4, "yield_median": 4})

    # `start` / `end` 是**结果区间**：年度口径每年独立（分红按除权日归年、股本用当年年末价），
    # 不存在跨年依赖，所以**不需要 warmup**，切年份即可。
    if start is not None:
        res = res[res.index >= pd.Timestamp(start).year]
    if end is not None:
        res = res[res.index <= pd.Timestamp(end).year]

    if year is not None:
        if int(year) not in res.index:
            raise KeyError(f"没有 {year} 年的股息率；可用年份：{list(res.index)}")
        return res.loc[[int(year)]]
    return res


# ======================================================================
# ETF 分组份额
# ======================================================================
#: 宽基 ETF 分组（**裸 6 位码**）。分组是**市场定义**，归数据层——消费方不该各自维护
#: 一份（两侧代码归一规则不一致会让派生列整体消失，且不报错）。
_ETF_GROUPS: dict[str, tuple[str, ...]] = {
    "sse50": ("510050", "510710", "510100", "510190"),
    "csi300": ("510300", "510310", "510330"),
    "csi1000": ("512100", "560010", "510580", "510510"),
}


def bare_code(name: object) -> str:
    """`sh510300` / `c510300` / `510300.SH` → `510300`。

    数据层给代码统一加了市场前缀，归一逻辑**只在这里有一份**。
    """
    digits = "".join(ch for ch in str(name) if ch.isdigit())
    return digits[-6:] if len(digits) >= 6 else str(name)


def _etf_group_wide(start: str | None = None, end: str | None = None, *,
                    path: Path | None = None,
                    warmup_obs: int | None = None) -> pd.DataFrame:
    """宽基 ETF **分组份额**（组内求和），`index=date`，列 = 组名 `sse50/csi300/csi1000`。

    **原生观测日有值、其余日期不出现（不 ffill）**——消费方是在观测日上算
    `pct_change`，先 ffill 会让非观测日的变化变成 0，口径就变了（实测均值差 −72%、
    66% 的日期变 0）。

    `start` 会按 `warmup_obs`（默认取注册表里的 2）往前多取几个**观测**，
    保证窗口内第一条也有 pct_change 的基准；算完由调用方切回 `[start, end]`。
    """
    obs = DERIVED["etf_group_shares"].warmup_obs if warmup_obs is None else int(warmup_obs)
    con = _conn(path)
    try:
        lo = None
        if start and obs > 0:
            rows = con.execute(
                "SELECT DISTINCT date FROM etf_shares WHERE date <= ? "
                "ORDER BY date DESC LIMIT ?", (str(start), obs)).fetchall()
            if rows:
                lo = min(str(r[0]) for r in rows)
        cond, args = [], []
        if lo:
            cond.append("date >= ?")
            args.append(lo)
        if end:
            cond.append("date <= ?")
            args.append(str(end))
        where = (" WHERE " + " AND ".join(cond)) if cond else ""
        df = pd.read_sql(f"SELECT code, date, shares FROM etf_shares{where}",
                         con, params=args)
    finally:
        con.close()

    cols = list(_ETF_GROUPS)
    if df.empty:
        return pd.DataFrame(columns=cols,
                            index=pd.DatetimeIndex([], name="date"), dtype=float)

    group_of = {c: g for g, codes in _ETF_GROUPS.items() for c in codes}
    # `all_dates` 必须取**全部 ETF**（含不在分组里的代码）的日期并集——旧实现的 `wide`
    # 就是全 24 只的透视表，`sum(axis=1)` 在"某组当天没有观测"时落 0.0。
    all_dates = pd.DatetimeIndex(pd.to_datetime(df["date"].unique())).sort_values()
    df["g"] = df["code"].map(lambda c: group_of.get(bare_code(c)))
    df = df.dropna(subset=["g"])
    if df.empty:
        return pd.DataFrame(columns=cols,
                            index=pd.DatetimeIndex([], name="date"), dtype=float)

    wide = df.pivot_table(index="date", columns="g", values="shares", aggfunc="sum")
    wide.index = pd.DatetimeIndex(pd.to_datetime(wide.index), name="date")
    # ⚠️ **刻意复刻旧实现的 bug**：旧的 `wide[cols].sum(axis=1)` 在某组当天
    # "一个观测都没有"时返回 **0.0**（pandas 对全 NaN 求和的默认行为），
    # 于是"没有数据"被写成"份额为 0"（2016 年有 162 个这样的格子）。
    # 本轮是重构、不是修语义，所以先按旧行为填 0 保住逐位一致；
    # 要修（改成 NaN）应当单独一轮，因为它会改变 ETF_DISPERSION 等派生列。
    wide = wide.reindex(index=all_dates)
    for g in cols:
        if g not in wide.columns:
            wide[g] = np.nan
    out = cast(pd.DataFrame, wide[cols].astype(float).fillna(0.0).sort_index())
    out.index.name = "date"
    # 内部版**不切片**：上层的派生量要靠这几行 warmup 算 pct_change
    return out


# ======================================================================
# ETF / 黄金的通用派生量（`shared/utils/features.py` 已删，别往那儿加特征）
# ======================================================================
# 为什么迁到数据层：这些量吃的是"哪一个 ETF 算宽基、分几组、央行持仓什么时候可见"，
# 全是**数据侧知识**。留在 shared/utils 就要求每个消费方自己拼面板列，
# 一旦列名/代码格式变，消费方会各自静默失效（列还在、值是空的）。
# 迁来之后 `series_map` 按名字给，形态与表同构。


def _raw_series(table: str, path: Path | None = None,
                start: str | None = None,
                end: str | None = None,
                warmup_obs: int = 0) -> pd.Series:
    """读一张 **single** 表的原始序列（`date → value`），可选按观测数往前多取。"""
    con = _conn(path)
    try:
        lo = None
        if start and warmup_obs > 0:
            rows = con.execute(
                f'SELECT DISTINCT date FROM "{table}" WHERE date <= ? '
                "ORDER BY date DESC LIMIT ?", (str(start), int(warmup_obs))).fetchall()
            if rows:
                lo = min(str(r[0]) for r in rows)
        cond, args = [], []
        if lo:
            cond.append("date >= ?")
            args.append(lo)
        if start and not lo:
            cond.append("date >= ?")
            args.append(str(start))
        if end:
            cond.append("date <= ?")
            args.append(str(end))
        where = (" WHERE " + " AND ".join(cond)) if cond else ""
        df = pd.read_sql(f'SELECT date, value FROM "{table}"{where} ORDER BY date',
                         con, params=args)
    finally:
        con.close()
    if df.empty:
        return pd.Series(dtype=float)
    s = pd.Series(df["value"].to_numpy(dtype=float),
                  index=pd.DatetimeIndex(pd.to_datetime(df["date"]), name="date"))
    return s.dropna()


def _calendar(table: str = "csi_all", path: Path | None = None) -> pd.DatetimeIndex:
    """某张表当作"交易日历"用的日期轴（`csi_all` 是 A 股主轴，`gold_cny` 是黄金主轴）。"""
    con = _conn(path)
    try:
        df = pd.read_sql(f'SELECT date FROM "{table}" ORDER BY date', con)
    finally:
        con.close()
    return pd.DatetimeIndex(pd.to_datetime(df["date"]), name="date")


def _place(series: pd.Series, cal: pd.DatetimeIndex) -> pd.Series:
    """把观测日落到"之后第一个交易日"（不复制到其它交易日）。"""
    out = pd.Series(index=cal, dtype=float)
    if len(series) == 0 or len(cal) == 0:
        return out
    pos = cal.searchsorted(pd.DatetimeIndex(series.index), side="left")
    keep = pos < len(cal)
    out.iloc[pos[keep]] = series.to_numpy()[keep]
    return out


def _slice(obj, start: str | None, end: str | None):
    """把结果切回 `[start, end]`。

    派生函数内部会按 warmup **往前多取**（否则窗口头部算不对），但**结果区间**
    只能是调用方要的那一段——不然"传窗口"会多出几行，窗口不变量（传窗口 ==
    全量切片）就不成立。
    """
    if isinstance(obj, pd.DataFrame) and obj.empty:
        return obj
    out = obj
    if start is not None:
        out = out[out.index >= pd.Timestamp(start)]
    if end is not None:
        out = out[out.index <= pd.Timestamp(end)]
    return out


def etf_group_shares(start: str | None = None, end: str | None = None, *,
                     path: Path | None = None,
                     warmup_obs: int | None = None) -> pd.DataFrame:
    """宽基 ETF 分组份额（公开入口）：`_etf_group_wide` 的结果切回 `[start, end]`。"""
    return cast(pd.DataFrame,
                _slice(_etf_group_wide(start, end, path=path,
                                       warmup_obs=warmup_obs), start, end))


def _etf_groups_frame(start: str | None, end: str | None,
                      path: Path | None, warmup_obs: int | None = None) -> pd.DataFrame:
    """ETF 分组份额（观测日索引），供下面四个 ETF 派生量共用。

    `warmup_obs` 必须由**需要多少历史观测**决定，不是一律 2：
    pct_change 只要 1 个，而 60 日滚动分位要 60 个。
    """
    return _etf_group_wide(start, end, path=path, warmup_obs=warmup_obs)


def etf_dispersion(start: str | None = None, end: str | None = None, *,
                   path: Path | None = None) -> pd.DataFrame:
    """宽基 ETF 申赎的**分歧度**：各组份额变化的截面标准差。

    ⚠️ 顺序不能动：`dropna → pct_change → std`，**ffill 交给调用方（adapter 的 daily 策略）**。
    先 ffill 再算变化率会让非观测日的 pct_change 变成 0，整条特征静默换掉
    （实测近 250 日均值 0.0478 → 0.0134，零值占比 0% → 66.4%）。
    """
    g = _etf_groups_frame(start, end, path)
    cols = list(_ETF_GROUPS)
    if g.empty:
        return pd.DataFrame(columns=["dispersion"],
                            index=pd.DatetimeIndex([], name="date"), dtype=float)
    parts = [g[c].dropna().pct_change() for c in cols if g[c].notna().any()]
    if len(parts) < 2:
        return pd.DataFrame(columns=["dispersion"],
                            index=pd.DatetimeIndex([], name="date"), dtype=float)
    s = pd.concat(parts, axis=1).std(axis=1).replace([np.inf, -np.inf], np.nan)
    return cast(pd.DataFrame, _slice(s.rename("dispersion").to_frame(), start, end))


def size_flow(start: str | None = None, end: str | None = None, *,
              path: Path | None = None) -> pd.DataFrame:
    """大小盘 ETF 份额变化之差（小盘 − 大盘）：资金在风格间的迁移。"""
    g = _etf_groups_frame(start, end, path)
    if g.empty or g["csi1000"].isna().all() or g["csi300"].isna().all():
        return pd.DataFrame(columns=["flow"],
                            index=pd.DatetimeIndex([], name="date"), dtype=float)
    s = (g["csi1000"].dropna().pct_change()
         - g["csi300"].dropna().pct_change())
    s = s.replace([np.inf, -np.inf], np.nan)
    return cast(pd.DataFrame, _slice(s.rename("flow").to_frame(), start, end))


def national_etf(start: str | None = None, end: str | None = None, *,
                 path: Path | None = None) -> pd.DataFrame:
    """国家队净申购：上证50 + 沪深300 两组份额合计的差分。"""
    g = _etf_groups_frame(start, end, path)
    if g.empty:
        return pd.DataFrame(columns=["net"],
                            index=pd.DatetimeIndex([], name="date"), dtype=float)
    parts = [g[c].dropna() for c in ("sse50", "csi300") if g[c].notna().any()]
    if not parts:
        return pd.DataFrame(columns=["net"],
                            index=pd.DatetimeIndex([], name="date"), dtype=float)
    s = sum(parts).diff().replace([np.inf, -np.inf], np.nan)
    return cast(pd.DataFrame, _slice(s.rename("net").to_frame(), start, end))


def national_etf_event(start: str | None = None, end: str | None = None, *,
                       path: Path | None = None) -> pd.DataFrame:
    """国家队异动：净申购超过滚动 60 日 95 分位 → 1，否则 0。

    返回**已对齐到交易日轴**的日频序列（不是观测日）：这个量是 0/1 标记，
    "没有观测"应当是 0 而不是 NaN——它的头部就是 0（旧实现 `fillna(0)` 的口径）。
    """
    # 60 个观测的滚动分位：必须真的往前取满 60 个观测，否则窗口起点的阈值会与全量不同
    g = _etf_groups_frame(start, end, path, warmup_obs=61)
    cal = _calendar("csi_all", path)
    empty = pd.DataFrame(columns=["event"],
                         index=pd.DatetimeIndex([], name="date"), dtype=float)
    if g.empty:
        return empty
    parts = [g[c].dropna() for c in ("sse50", "csi300") if g[c].notna().any()]
    if not parts:
        return empty
    nat = sum(parts)
    dn = nat.diff()
    thr = dn.rolling(60, min_periods=40).quantile(0.95)
    s = (dn > thr).astype(float).reindex(cal, method="ffill").fillna(0.0)
    # `start`/`end` 是**结果区间**：先按整条日历 ffill（阈值/标记依赖历史），再切窗口
    if start is not None:
        s = s[s.index >= pd.Timestamp(start)]
    if end is not None:
        s = s[s.index <= pd.Timestamp(end)]
    s.index.name = "date"
    return cast(pd.DataFrame, s.rename("event").to_frame())


def _gold_flow(table: str, start: str | None, end: str | None,
               path: Path | None, warmup_obs: int = 3) -> pd.DataFrame:
    """单表存量 → 流量：相邻观测差分，落在**可见日之后的第一个交易日**。

    可见日 = 观测日 + `metadata.lag_days`（央行购金 45 天、ETF 持仓 40 天）。
    旧实现把差分落在观测日（季末）——那等于用了一份 40 多天后才公布的数据（前视）。
    """
    # warmup_obs=3 而不是 2：差分要"上上个"观测做基准——只取 2 个的话，
    # 第一个进入窗口的观测没有基准，窗口内会缺一笔 → 所以 warmup 要多取一个观测。
    s = _raw_series(table, path, start, end, warmup_obs=warmup_obs)
    if len(s) < 2:
        return pd.DataFrame(columns=["flow"],
                            index=pd.DatetimeIndex([], name="date"), dtype=float)
    lag = 0
    try:
        con = _conn(path)
        try:
            row = con.execute("SELECT lag_days FROM metadata WHERE name=?",
                              (table,)).fetchone()
        finally:
            con.close()
        lag = int(row[0] or 0) if row else 0
    except Exception:  # noqa: BLE001
        lag = 0
    if lag:
        s = s.copy()
        s.index = s.index + pd.Timedelta(days=lag)
    flow = s.diff().dropna().replace([np.inf, -np.inf], np.nan)
    placed = _place(flow, _calendar("gold_cny", path))
    placed.index.name = "date"
    return cast(pd.DataFrame, _slice(placed.rename("flow").to_frame(), start, end))


def cb_gold_buy(start: str | None = None, end: str | None = None, *,
                path: Path | None = None) -> pd.DataFrame:
    """央行购金（季度）：`cb_holdings` 的相邻差分，落在可见日。"""
    return _gold_flow("cb_holdings", start, end, path)


def etf_flow(start: str | None = None, end: str | None = None, *,
             path: Path | None = None) -> pd.DataFrame:
    """黄金 ETF 持仓变化（月度）：`gold_etf_holdings` 的相邻差分，落在可见日。"""
    return _gold_flow("gold_etf_holdings", start, end, path)


# ======================================================================
# 派生量注册表
# ======================================================================
@dataclass(frozen=True)
class Derived:
    """一个派生量：**名字 → 算它的函数 + 依赖 + 窗口 + 列**。

    为什么不放进 `metadata`：派生量不是库里的表（不落表、无 sync_log），
    硬塞进 metadata 会让 `check` / `/data` 页分不清"缺表"和"该现算"。
    注册表只给 `series_map` 认名字用。

    `warmup_*`：算 `[start, end]` 时**必须往前多取**多少（单位三选一）。
    - `warmup_days`：日频派生（按日历天）
    - `warmup_years`：年度派生
    - `warmup_obs`：按"上一次观测"（低频序列做 pct_change/diff 时）
    区间派生量遵守窗口切片不变量。截面派生量必须提供截面日期。
    """

    func: Callable
    depends: tuple[str, ...]
    period: str                 # D / W / M / Q / Y
    columns: tuple[str, ...]
    doc: str
    warmup_days: int = 0
    warmup_years: int = 0
    warmup_obs: int = 0
    shape: Literal["wide", "long"] = "wide"
    snapshot: bool = False
    depends_note: str = ""      # 依赖的**语义边界**：换源/补数会让结果变的地方


#: 派生量注册表：`series_map` 见到这些名字就调 `func(start, end)`，不当表读。
DERIVED: dict[str, Derived] = {
    "market_cap": Derived(
        func=_market_cap_snapshot,
        depends=("stock_daily", "shares_history"),
        period="D",
        columns=("mcap",),
        doc="个股市值单日截面（元），缺股本保留 NaN",
        shape="long",
        snapshot=True,
        depends_note="截止日内最近有效收盘价，乘实际取价日对应的有效股本。",
    ),
    "breadth": Derived(
        func=breadth,
        depends=("stock_daily",),
        period="D",
        columns=tuple(_COLUMNS),
        doc="全市场涨跌家数（按板块分档判涨跌停）",
        # 只为了算"前收"：与 `_LOOKBACK_DAYS` 同一个数（改一处改两行，别让它漂）
        warmup_days=_LOOKBACK_DAYS,
        depends_note=(
            "依赖 `stock_daily` 的**未复权收盘 + 当日是否有成交**。"
            "三个语义边界：① 退市股不在表里 → 幸存者偏差；"
            "② 未复权 → 除权日会被算成大跌（分红季几十只）；"
            "③ `company.name` 是**当前**快照 → 历史某天是否 ST 无从得知。"
            "这三点任一变化，adv/dec/limit_up 的口径就变。"
        ),
    ),
    "dividend_yield": Derived(
        func=dividend_yield,
        depends=("adj_factor", "stock_daily", "shares_history"),
        period="Y",
        columns=tuple(_YIELD_COLUMNS),
        doc="年度股息率（市值加权与分红股中位数）",
        # 年度口径**每年独立**（分红按除权日归年、分母用当年年末价），没有跨年依赖
        warmup_years=0,
        depends_note=(
            "用 `adj_factor` 的除权日归年，取 `stock_daily` 各股当年最后一条收盘，"
            "按该收盘日在 `shares_history` 查询股本。默认模式允许最早一期股本兜底。"
        ),
    ),
    "etf_group_shares": Derived(
        func=etf_group_shares,
        depends=("etf_shares",),
        period="D",
        columns=tuple(_ETF_GROUPS),
        doc="宽基 ETF 分组份额（按组求和，原生观测日有值、不 ffill）",
        warmup_obs=2,          # pct_change 要上一次观测
        depends_note=(
            "ETF 码表/分组定义（`_ETF_GROUPS`）变了，组内求和就变——"
            "分组知识归数据层，消费方不要再自己维护一份。"
            "另外 `etf_shares` 只覆盖上交所的这 24 只，深市宽基（sz159xxx）不在里面。"
        ),
    ),
    "etf_dispersion": Derived(
        func=etf_dispersion,
        depends=("etf_shares",),
        period="D",
        columns=("dispersion",),
        doc="宽基 ETF 申赎分歧度（组份额变化的截面标准差；观测日有值，由调用方 ffill）",
        warmup_obs=2,
        depends_note="同 etf_group_shares：分组定义/ETF 码表一变，std 就变。",
    ),
    "size_flow": Derived(
        func=size_flow,
        depends=("etf_shares",),
        period="D",
        columns=("flow",),
        doc="大小盘 ETF 份额变化之差（小盘 − 大盘）",
        warmup_obs=2,
        depends_note="同 etf_group_shares；另注意组划分（csi1000 算小、csi300 算大）是市场定义。",
    ),
    "national_etf": Derived(
        func=national_etf,
        depends=("etf_shares",),
        period="D",
        columns=("net",),
        doc="国家队净申购（上证50 + 沪深300 组份额合计的差分）",
        warmup_obs=2,
        depends_note="同 etf_group_shares；'国家队'的组划分（sse50 + csi300）是口径，不是事实。",
    ),
    "national_etf_event": Derived(
        func=national_etf_event,
        depends=("etf_shares",),
        period="D",
        columns=("event",),
        doc="国家队异动（净申购 > 滚动 60 日 95 分位 → 1）",
        warmup_days=120,       # 60 个观测的滚动分位 + 长假余量
        depends_note="分位窗口/阈值（60 日、95%）改了就变；返回日频 0/1，头部为 0。",
    ),
    "cb_gold_buy": Derived(
        func=cb_gold_buy,
        depends=("cb_holdings",),
        period="Q",
        columns=("flow",),
        doc="央行购金（季度存量差分，落在可见日）",
        warmup_obs=3,
        depends_note=(
            "`cb_holdings` 是**季度**存量、`lag_days=45`；差分落在可见日而非季末"
            "（旧实现落在季末 = 前视）。换源/改 lag 会整体平移。"
        ),
    ),
    "etf_flow": Derived(
        func=etf_flow,
        depends=("gold_etf_holdings",),
        period="M",
        columns=("flow",),
        doc="黄金 ETF 持仓变化（月度存量差分，落在可见日）",
        warmup_obs=3,
        depends_note="`gold_etf_holdings` 月频、`lag_days=40`；差分落在可见日（防前视）。",
    ),
}

