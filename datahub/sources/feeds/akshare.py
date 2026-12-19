"""akshare 源：指数 / 期货 / 利率 / 宏观 / ETF 份额 / 年度分红。

akshare 很重、列名常变，所以只在这个文件里出现；`_ak()` 懒加载，import 本模块不会
把 akshare 拉起来（`update.py` 只 import `SOURCES`）。
"""

from __future__ import annotations

from functools import partial
import sqlite3

from datahub.core.schema import DATA_SCHEMA_STATEMENTS
from datahub.core.write import single_value_differences
from datahub.core.metadata_maintenance import MONEY_TABLES
from datahub.core.write import write_dated_series, write_dated_wide, write_long, write_multi
from datahub.sources.base import series_dataset
from datahub.registration import BUSINESS_TARGET, Dataset, IntakeOptions, SyncPlan, provider_source

import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

import pandas as pd

from datahub.sources.base import (long_observations, history_start, _clip, dated_values, _existing_keys, _read_cached,
                                      _with_prefix)


INDEX_ETFS: dict[str, list[str]] = {
    "SSE50": ["510050", "510710", "510100", "510190"],
    "CSI300": ["510300", "510310", "510330", "159919", "159925"],
    "CSI1000": ["512100", "560010", "159845", "510580", "159968", "510510"],
    "CSI2000": ["159531", "563300", "563200", "562660"],
    "DIVIDEND": ["515080", "515180", "515890", "159589"],
    "STAR": ["589000", "589080", "589300", "589630", "589660"],
}


_lock = threading.Lock()



MONEY_NOTE = "货币供应，一并取 4 张表"

def _ak():
    import akshare as ak
    return ak


def _ohlcv(d: pd.DataFrame, date_col: str, start: str, end: str,
           volume_cols: tuple[str, ...] = ("volume", "成交量", "amount")) -> pd.DataFrame:
    """源表 → 标准 OHLCV（列名固定 `open/high/low/close/volume`）。

    两个源（腾讯指数、新浪期货）原来各写一遍"设索引 + 改列名 + 转数值 + 截区间"，
    列名一个英文一个中文。`volume_cols` 是按优先级试的成交量列：
    腾讯的 `amount` 才是成交额（`volume` 是手），所以调用方把 `amount` 排前面。
    """
    frame = d.copy()
    frame.index = pd.to_datetime(frame[date_col])
    frame = frame.sort_index()
    out: dict[str, object] = {}
    for name, cands in (("open", ("open", "开盘价")), ("high", ("high", "最高价")),
                        ("low", ("low", "最低价")), ("close", ("close", "收盘价")),
                        ("volume", volume_cols)):
        col = next((c for c in cands if c in frame.columns), None)
        out[name] = pd.to_numeric(frame[col], errors="coerce") if col else np.nan
    return pd.DataFrame(out).loc[start:end].dropna(how="all")


def index_tx(symbol: str, start: str, end: str, table: str = "", **_) -> pd.DataFrame:
    """腾讯指数日线 → OHLCV。"""
    if table:
        start = history_start(start, end, (table,), days=14)
    return _ohlcv(_ak().stock_zh_index_daily_tx(symbol=symbol), "date", start, end,
                  volume_cols=("amount", "volume"))


def index_sina(symbol: str, start: str, end: str, table: str = "", **_) -> pd.Series:
    if table:
        start = history_start(start, end, (table,), days=14)
    d = _ak().stock_zh_index_daily(symbol=symbol)
    d["date"] = pd.to_datetime(d["date"])
    return _clip(d.set_index("date")["close"].astype(float), start, end)


def fut_daily(symbol: str, start: str, end: str, table: str = "", **_) -> pd.DataFrame:
    """上期所主力连续（沪金 OHLCV）。"""
    if table:
        start = history_start(start, end, (table,), days=14)
    return _ohlcv(_ak().futures_main_sina(symbol=symbol), "日期", start, end,
                  volume_cols=("成交量", "volume"))


def fut_hold(symbol: str, start: str, end: str, table: str = "", **_) -> pd.Series:
    if table:
        start = history_start(start, end, (table,), days=14)
    d = _ak().futures_main_sina(symbol=symbol)
    d["日期"] = pd.to_datetime(d["日期"])
    return _clip(pd.to_numeric(d.set_index("日期")["持仓量"], errors="coerce"), start, end)


def margin_total(start: str, end: str, table: str = "", **_) -> pd.Series:
    """沪深两融余额合计（亿元）。接口按年取，所以逐年循环。"""
    if table:
        start = history_start(start, end, (table,), days=14)
    ak = _ak()
    out = []
    for y in range(pd.Timestamp(start).year, pd.Timestamp(end).year + 1):
        try:
            out.append(ak.stock_margin_sse(start_date=f"{y}0101", end_date=f"{y}1231"))
        except Exception:  # noqa: BLE001
            continue
    if not out:
        raise RuntimeError("两融接口全部失败")
    d = pd.concat(out)
    d["信用交易日期"] = pd.to_datetime(d["信用交易日期"], format="%Y%m%d", errors="coerce")
    s = pd.to_numeric(d["融资余额"], errors="coerce") / 1e8
    return _clip(s.groupby(d["信用交易日期"]).sum().sort_index(), start, end)


def _month_index(labels: pd.Series) -> pd.DatetimeIndex:
    """「2026年09月份」/「2026-09」→ DatetimeIndex（**不动日号**）。

    统计局/央行的月份标签是月初；归到月末是调用方的事（见 `_cn_month`），
    因为 `m1_*`/`m2_*` 历史行是按月初入库的，擅自改成月末会造出"同月两行"。
    """
    s = (labels.astype(str).str.replace("年", "-", regex=False)
         .str.replace("月份", "", regex=False).str.replace("月", "", regex=False))
    return pd.DatetimeIndex(pd.to_datetime(s))


def _cn_month(d: pd.DataFrame, col: str) -> pd.Series:
    # 月份标签是月初（2026-09-01），统一归到月末，与库里的日期约定一致
    idx = _month_index(d["月份"]) + pd.offsets.MonthEnd(0)
    s = pd.Series(pd.to_numeric(d[col], errors="coerce").to_numpy(), index=idx)
    return s.dropna().sort_index()


def cn_cpi(start: str, end: str, table: str = "", **_) -> pd.Series:
    if table:
        start = history_start(start, end, (table,), days=120)
    return _clip(_cn_month(_ak().macro_china_cpi(), "全国-同比增长"), start, end)


def cn_ppi(start: str, end: str, table: str = "", **_) -> pd.Series:
    if table:
        start = history_start(start, end, (table,), days=120)
    return _clip(_cn_month(_ak().macro_china_ppi(), "当月同比增长"), start, end)


def cn_pmi(start: str, end: str, table: str = "", **_) -> pd.Series:
    if table:
        start = history_start(start, end, (table,), days=120)
    return _clip(_cn_month(_ak().macro_china_pmi(), "制造业-指数"), start, end)


def cn_retail(start: str, end: str, table: str = "", **_) -> pd.Series:
    """社零累计同比（旧口径，保留对照）。"""
    if table:
        start = history_start(start, end, (table,), days=120)
    return _clip(_cn_month(_ak().macro_china_consumer_goods_retail(), "累计-同比增长"), start, end)


def cn_retail_mom(start: str, end: str, table: str = "", **_) -> pd.Series:
    """社零**当月同比**。位置/边际都用它——累计同比带季节性。"""
    if table:
        start = history_start(start, end, (table,), days=120)
    return _clip(_cn_month(_ak().macro_china_consumer_goods_retail(), "同比增长"), start, end)


def cn_money(start: str, end: str, table: str = "", **_) -> pd.DataFrame:
    if table:
        start = history_start(start, end, MONEY_TABLES, days=120)
    d = _ak().macro_china_money_supply()
    idx = _month_index(d["月份"])          # 保持月初（库里 m1/m2 的历史约定）

    def pick(key, kw):
        c = next((x for x in d.columns if key in str(x) and kw in str(x)), None)
        return pd.to_numeric(d[c], errors="coerce").to_numpy() if c else np.nan

    out = pd.DataFrame({"m1_yoy": pick("M1", "同比"), "m2_yoy": pick("M2", "同比"),
                        "m1_level": pick("M1", "数量"), "m2_level": pick("M2", "数量")},
                       index=idx).dropna(how="all").sort_index()
    return out.loc[start:end]


def _econ_calendar(d: pd.DataFrame, start: str, end: str) -> pd.Series:
    idx = pd.to_datetime(d["日期"], errors="coerce")
    s = pd.Series(pd.to_numeric(d["今值"], errors="coerce").to_numpy(), index=idx)
    s = s.dropna().sort_index()
    return _clip(s[~s.index.duplicated(keep="last")], start, end)


def cn_industrial(start: str, end: str, table: str = "", **_) -> pd.Series:
    if table:
        start = history_start(start, end, (table,), days=120)
    return _econ_calendar(_ak().macro_china_industrial_production_yoy(), start, end)


def cn_exports(start: str, end: str, table: str = "", **_) -> pd.Series:
    if table:
        start = history_start(start, end, (table,), days=120)
    return _econ_calendar(_ak().macro_china_exports_yoy(), start, end)


def stock_market_cap(start: str, end: str, table: str = "", **_) -> pd.DataFrame:
    if table:
        start = history_start(start, end, MARKET_CAP_TABLES, days=120)
    d = _ak().macro_china_stock_market_cap()
    raw = (d[d.columns[0]].astype(str).str.replace("年", "-", regex=False)
           .str.replace("月份", "", regex=False).str.replace("月", "", regex=False))
    idx = pd.to_datetime(raw, format="%Y-%m", errors="coerce")
    d = d.loc[idx.notna()].copy()
    d.index = idx[idx.notna()]
    d = d.sort_index()

    def total(prefix):
        cols = [c for c in d.columns if str(c).startswith(prefix)]
        return d[cols].apply(pd.to_numeric, errors="coerce").sum(axis=1, min_count=1)
    out = pd.DataFrame({"total_shares": total("发行总股本"),
                        "total_mktcap": total("市价总值")})
    return out.loc[start:end].dropna(how="all")


def _fetch_etf_day(date: str, tries: int = 4) -> list[dict]:
    import akshare as ak

    for i in range(tries):
        try:
            df = ak.fund_etf_scale_sse(date=date)
            sub = df[df["基金代码"].isin(ALL_ETFS)]
            ts = pd.Timestamp(f"{date[:4]}-{date[4:6]}-{date[6:]}")
            return [{"date": ts, "code": str(r["基金代码"]).zfill(6),
                     "shares": float(r["基金份额"])} for _, r in sub.iterrows()]
        except Exception:  # noqa: BLE001
            time.sleep(1.5 * (i + 1) + random.random())
    return []


ETF_DEFAULT_WEEKS = 8


def etf_shares(start: str, end: str, weeks: int | None = ETF_DEFAULT_WEEKS,
               workers: int = 6, table: str = "etf_shares", **_) -> pd.DataFrame:
    """ETF 份额（**long**：一行一个 `code / date / shares`，code 带市场前缀）。

    **以库里已有的日期为缓存**：只补缺的交易日，不依赖本地 CSV。
    默认只看最近 `weeks` 周（接口每次约 8 秒，全历史要几小时）。

    注意：akshare 的 `基金代码` 是裸 6 位（`510050`），`ALL_ETFS` 也按裸码比对，
    只在**入库前**统一加前缀（`_with_prefix`）。
    """
    start = min(start, str((pd.Timestamp(end) - pd.Timedelta(weeks=weeks)).date())) if weeks else start
    begin = max(pd.Timestamp(start),
                pd.Timestamp(end) - pd.Timedelta(weeks=weeks) if weeks else pd.Timestamp(start))
    days = pd.bdate_range(start=begin, end=end)
    have = _existing_keys(table, lambda d: str(pd.Timestamp(d).date()))
    todo = [d for d in days if str(d.date()) not in have]

    rows: list[dict] = []

    def work(d):
        got = _fetch_etf_day(d.strftime("%Y%m%d"))
        with _lock:
            rows.extend(got)

    if todo:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(work, todo))

    frames: list[pd.DataFrame] = []
    old = _read_cached(table)               # 带上库里已有的，保证 upsert 后仍是完整表
    if len(old):
        frames.append(old)
    if rows:
        frames.append(pd.DataFrame(rows))
    if not frames:
        raise RuntimeError("ETF 份额没有取到任何数据")

    out = pd.concat(frames, ignore_index=True)
    out["code"] = out["code"].map(_with_prefix)
    out["date"] = pd.to_datetime(out["date"])
    out = (out.drop_duplicates(subset=["code", "date"], keep="last")
              .sort_values(["code", "date"]))
    out = out[(out["date"] >= pd.Timestamp(start)) & (out["date"] <= pd.Timestamp(end))]
    return out[["code", "date", "shares"]].reset_index(drop=True)


ALL_ETFS = sorted({c for cs in INDEX_ETFS.values() for c in cs})

#: 不是真实股本变动的"原因"（季报/半年报/年报的例行快照，约占 58%）
NOT_EVENT: frozenset[str] = frozenset({"定期报告"})
#: 万股 → 股
WAN = 1e4
#: 股本事件抓取的并发度：**必须是 1**。akshare 的巨潮接口用 `py_mini_racer`（V8）算签名，
#: 该引擎**不是线程安全的**（多线程会 native crash，不是可捕获异常）。
#: 串行 5,580 只 ≈ 40 分钟；要加速只能换进程池（每进程独立 JS 上下文）。
WORKERS = 1


def _prefixed(code: str) -> str | None:
    """6 位裸码 → `sh/sz/bj` 前缀；无法判定返回 `None`。按**代码段**判，不按首字符。"""
    c = str(code).strip().zfill(6)
    if not c.isdigit() or len(c) != 6:
        return None
    if c.startswith("920") or c[0] in "48":
        return "bj" + c
    if c.startswith("6") or c.startswith("900"):
        return "sh" + c
    if c.startswith("0") or c.startswith("3") or c.startswith("200"):
        return "sz" + c
    return None


def share_change_normalize(raw: pd.DataFrame, *, code_col: str = "证券代码",
                     date_col: str = "变动日期", reason_col: str = "变动原因",
                     rcode_col: str = "变动原因编码", total_col: str = "总股本",
                     float_col: str = "已流通股份") -> tuple[pd.DataFrame, dict]:
    """原始明细（csv 或接口返回）→ 待入库的 event 行 + 统计。

    列名可覆盖（csv 与 akshare 返回的列名一致，但留出参数以防上游改名）。
    """
    n_all = len(raw)
    df = pd.DataFrame({
        "code": raw[code_col].map(_prefixed),
        "date": pd.to_datetime(raw[date_col], errors="coerce").dt.strftime("%Y-%m-%d"),
        "event_type": raw[reason_col].astype(str).str.strip(),
        "event_code": raw[rcode_col].astype(str).str.strip(),
        "total_after": pd.to_numeric(raw[total_col], errors="coerce") * WAN,
        "float_after": pd.to_numeric(raw[float_col], errors="coerce") * WAN,
    })
    stats: dict = {"原始行数": n_all}
    n_bad = int(df["code"].isna().sum())
    stats["代码无法映射"] = n_bad
    if n_bad:
        # **不许静默跳过**：静默跳过和静默写错一样危险（只是方向相反）。
        # 这些是深 B 老代码段（`201xxx`），不在 A 股池里；猜个前缀写进库，
        # 将来做全市场统计会把 B 股算进去，且没人会想到要剔除。
        bad = sorted(set(raw.loc[df["code"].isna(), code_col].astype(str)))
        stats["跳过原因"] = (f"深 B 老代码段（{bad[0]} 一类，{len(bad)} 个代码），"
                          f"不在 A 股池 → 不猜前缀、不写库")
    stats["日期无法解析"] = int(df["date"].isna().sum())
    df = df.dropna(subset=["code", "date"])

    is_report = df["event_type"].isin(NOT_EVENT)
    stats["定期报告（剔除）"] = int(is_report.sum())
    df = df[~is_report].copy()

    # 同一 (code, date) 多条（送股+转增同日分两条）→ 合并成一行，原因用 `、` 连
    df = df.sort_values(["code", "date"], kind="stable")
    dup = df.duplicated(subset=["code", "date"], keep=False)
    stats["同码同日多条"] = int(dup.sum())
    if dup.any():
        agg = (df[dup].groupby(["code", "date"], as_index=False)
                 .agg(event_type=("event_type", lambda s: "、".join(dict.fromkeys(s))),
                      event_code=("event_code", lambda s: ",".join(dict.fromkeys(s))),
                      total_after=("total_after", "last"),
                      float_after=("float_after", "last")))
        df = pd.concat([df[~dup], agg], ignore_index=True)
        df = df.sort_values(["code", "date"], kind="stable")

    # `delta_total` = 与**上一笔变动**的总股本差；第一笔没有上一笔 → NaN
    # （不用 0 硬填：那会把"上市"记成 +0，看不出是从 0 到 N）。
    prev = df.groupby("code", sort=False)["total_after"].shift(1)
    df["delta_total"] = df["total_after"] - prev

    stats["事件行"] = len(df)
    stats["涉及证券"] = int(df["code"].nunique())
    stats["日期范围"] = f"{df['date'].min()} ~ {df['date'].max()}" if len(df) else "—"
    return df, stats


def _share_change_one(raw_code: str, start: str, end: str) -> pd.DataFrame:
    """抓一只的变动历史 → 规范化 event 行（失败抛给调用方计失败）。"""
    ak = _ak()
    df = ak.stock_share_change_cninfo(symbol=raw_code, start_date=start.replace("-", ""),
                                      end_date=end.replace("-", ""))
    if df is None or len(df) == 0:
        return pd.DataFrame()
    out, _ = share_change_normalize(df)
    return out


def share_change(start: str = "1990-01-01", end: str = "",
                 *, max_codes: int = 0, table: str = "", **_) -> pd.DataFrame:
    """全市场股本变动**事件**（增量：每只从库内最新一条 event 的日期接着抓）。

    ⚠️ **签名必须收 `table=` 和 `**_`**：`update.run()` 对所有源的调用约定是
    `s.func(start=, end=, table=<表名>, **s.params)`。少一个 `table` 就是
    `TypeError: share_change() got an unexpected keyword argument 'table'`
    —— 单测测不到，只有在真实命令里才暴露。
    """
    from datahub.core.conn import connect

    # `--param max_codes=20` 传来的是**字符串**（CLI 是文本），这里必须自己转
    max_codes = int(max_codes or 0)
    if not end:
        end = pd.Timestamp.today().strftime("%Y-%m-%d")
    con = connect()
    try:
        codes = [str(r[0]) for r in con.execute("SELECT code FROM company ORDER BY code")]
        # **表不存在 = 空库**（换机器 / 灾难恢复 / 新环境）：
        # 不能抛 `OperationalError: no such table`，要当成"没有任何已抓日期"→ 全量抓。
        try:
            latest = dict(con.execute(
                "SELECT code, MAX(date) FROM shares_history GROUP BY code"))
        except sqlite3.OperationalError:
            latest = {}
    finally:
        con.close()
    if not codes:
        raise RuntimeError("company 表为空：先跑一次 update --only company")
    if max_codes:
        codes = codes[:max_codes]

    frames: list[pd.DataFrame] = []
    failures: list[str] = []
    for k, full in enumerate(codes, 1):
        raw = full[2:] if full[:2] in ("sh", "sz", "bj") else full
        try:
            d = _share_change_one(raw, latest.get(full) or min(start, "2000-01-01"), end)
        except Exception:  # noqa: BLE001
            failures.append(full)
            continue
        if len(d):
            frames.append(d)
        if k % 500 == 0:
            print(f"  shares_history 抓取：{k}/{len(codes)}", flush=True)
    if failures:
        print(f"  shares_history：{len(failures)} 只抓取失败（前 5：{failures[:5]}）")
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True).drop_duplicates(
        subset=["code", "date"], keep="last")


def _validate_money(content: pd.DataFrame) -> dict[str, pd.DataFrame]:
    if not isinstance(content, pd.DataFrame):
        raise ValueError("货币供应输入须为 DataFrame")
    data = content.set_index("date") if "date" in content.columns else content
    if len(data.columns) != len(MONEY_TABLES) or set(data.columns) != set(MONEY_TABLES):
        raise ValueError(f"货币供应输入须包含列：{', '.join(MONEY_TABLES)}")
    dates = pd.DatetimeIndex(pd.to_datetime(data.index, format="%Y-%m-%d", errors="raise"))
    if (dates.isna().any() or dates.tz is not None or dates.has_duplicates
            or not dates.is_month_start.all() or not (dates == dates.normalize()).all()):
        raise ValueError("货币供应日期必须为不重复的月初日")
    frames = {}
    for table in MONEY_TABLES:
        values = pd.to_numeric(data[table], errors="raise").to_numpy(dtype=float)
        present = ~np.isnan(values)
        if not np.isfinite(values[present]).all():
            raise ValueError(f"{table} 包含非有限值")
        frames[table] = pd.DataFrame({"date": dates[present], "value": values[present]}).sort_values(
            "date", ignore_index=True)
    return frames


def _write_money(con: sqlite3.Connection, table: str, rows: pd.DataFrame) -> int:
    if rows.empty:
        return 0
    values = rows.set_index("date")["value"]
    return write_multi(con, table, values, rows["date"].max().date().isoformat())


def _finish_money(con: sqlite3.Connection, tables: tuple[str, ...]) -> None:
    from datahub.core.metadata_maintenance import ensure_metadata, refresh_metadata

    for statement in DATA_SCHEMA_STATEMENTS:
        con.execute(statement)
    ensure_metadata(con, commit=False)
    con.executemany("UPDATE metadata SET note=? WHERE name=?", ((MONEY_NOTE, table) for table in tables))
    refresh_metadata(con, commit=False)


MONEY_DATASET = Dataset(
    "cn_money", (BUSINESS_TARGET,), MONEY_TABLES, _validate_money,
    partial(single_value_differences, tolerance=0), inputs=("standard",),
    intake=IntakeOptions(("standard",)), write_table=_write_money, finish_intake=_finish_money,
)


def _validate_ohlcv(content: pd.DataFrame) -> pd.DataFrame:
    if (not isinstance(content, pd.DataFrame) or not content.columns.is_unique
            or not len(content.columns) or set(content.columns) - {"open", "high", "low", "close", "volume"}):
        raise ValueError("指数宽表须返回唯一的 OHLCV 字段，可返回其中一部分")
    return dated_values(content)


MARKET_CAP_TABLES = ("total_shares", "total_mktcap")


def _validate_stock_market_cap(content: pd.DataFrame) -> dict[str, pd.DataFrame]:
    if (not isinstance(content, pd.DataFrame) or not content.columns.is_unique
            or not set(MARKET_CAP_TABLES) <= set(content.columns)):
        raise ValueError(f"交易所月度统计须包含列：{', '.join(MARKET_CAP_TABLES)}")
    normalized = dated_values(content[list(MARKET_CAP_TABLES)])
    if not normalized["date"].dt.is_month_start.all():
        raise ValueError("交易所月度统计须以月初标记")
    return {table: normalized[["date", table]].rename(columns={table: "value"})
            for table in MARKET_CAP_TABLES}


CSI_ALL_DATASET = Dataset(
    "csi_all", (BUSINESS_TARGET,), ("csi_all",), _validate_ohlcv,
    inputs=("standard",), write_table=write_dated_wide,
)

STOCK_MARKET_CAP_DATASET = Dataset(
    "stock_market_cap", (BUSINESS_TARGET,), MARKET_CAP_TABLES, _validate_stock_market_cap,
    inputs=("standard",), write_table=write_dated_series,
)


GOLD_CNY_DATASET = Dataset(
    "gold_cny", (BUSINESS_TARGET,), ("gold_cny",), _validate_ohlcv,
    inputs=("standard",), write_table=write_dated_wide,
)


SHARES_HISTORY_DATASET = Dataset(
    "shares_history", (BUSINESS_TARGET,), ("shares_history",),
    partial(long_observations, table="shares_history", required=("total_after",)),
    inputs=("standard",), write_table=write_long,
)

ETF_SHARES_DATASET = Dataset(
    "etf_shares", (BUSINESS_TARGET,), ("etf_shares",),
    partial(long_observations, table="etf_shares", required=("shares",)),
    inputs=("standard",), write_table=write_long,
)


DECLARATIONS = (
    provider_source('shares_history', ('shares_history',), share_change,
                    dataset=SHARES_HISTORY_DATASET),
    provider_source('csi_all', ('csi_all',), index_tx,
                    params={'symbol': 'sh000985'}, dataset=CSI_ALL_DATASET),
    provider_source('csi300', ('csi300',), index_sina,
                    params={'symbol': 'sh000300'}, dataset=series_dataset('csi300')),
    provider_source('csi1000', ('csi1000',), index_sina,
                    params={'symbol': 'sh000852'}, dataset=series_dataset('csi1000')),
    provider_source('gold_cny', ('gold_cny',), fut_daily,
                    params={'symbol': 'AU0'}, dataset=GOLD_CNY_DATASET),
    provider_source('gold_open_interest', ('gold_open_interest',), fut_hold,
                    params={'symbol': 'AU0'}, dataset=series_dataset('gold_open_interest')),
    provider_source('margin_balance', ('margin_balance',), margin_total,
                    dataset=series_dataset('margin_balance')),
    provider_source('cpi_yoy', ('cpi_yoy',), cn_cpi,
                    dataset=series_dataset('cpi_yoy')),
    provider_source('ppi_yoy', ('ppi_yoy',), cn_ppi,
                    dataset=series_dataset('ppi_yoy')),
    provider_source('pmi', ('pmi',), cn_pmi,
                    dataset=series_dataset('pmi')),
    provider_source('cn_money', MONEY_TABLES, cn_money,
                    dataset=MONEY_DATASET),
    provider_source('retail_sales', ('retail_sales',), cn_retail,
                    dataset=series_dataset('retail_sales')),
    provider_source('retail_sales_mom', ('retail_sales_mom',), cn_retail_mom,
                    dataset=series_dataset('retail_sales_mom')),
    provider_source('industrial_yoy', ('industrial_yoy',), cn_industrial,
                    dataset=series_dataset('industrial_yoy')),
    provider_source('exports_yoy', ('exports_yoy',), cn_exports,
                    dataset=series_dataset('exports_yoy')),
    provider_source('stock_market_cap', MARKET_CAP_TABLES, stock_market_cap,
                    dataset=STOCK_MARKET_CAP_DATASET),
    provider_source('etf_shares', ('etf_shares',), etf_shares,
                    dataset=ETF_SHARES_DATASET, params={'weeks': ETF_DEFAULT_WEEKS}),
)

PLANS = (
    SyncPlan('shares_history', 'long', enabled=False, min_interval_days=90, note='股本变动事件（巨潮）；季度或手动跑，约 5-7 分钟', backfill=share_change),
    SyncPlan('csi_all', 'wide', note='腾讯指数 OHLCV', gap_policy="periods"),
    SyncPlan('csi300', 'series', note='新浪指数收盘', gap_policy="periods"),
    SyncPlan('csi1000', 'series', note='新浪指数收盘', gap_policy="periods"),
    SyncPlan('gold_cny', 'wide', note='上期所主力连续', gap_policy="periods"),
    SyncPlan('gold_open_interest', 'series', note='上期所持仓量', gap_policy="periods"),
    SyncPlan('margin_balance', 'series', note='沪深两融合计', gap_policy="periods"),
    SyncPlan('cpi_yoy', 'series', note='统计局月度', gap_policy="periods"),
    SyncPlan('ppi_yoy', 'series', note='统计局月度', gap_policy="periods"),
    SyncPlan('pmi', 'series', note='统计局月度', gap_policy="periods"),
    SyncPlan('cn_money', 'split', note=MONEY_NOTE, gap_policy="periods"),
    SyncPlan('retail_sales', 'series', note='社零累计同比（旧口径）'),
    SyncPlan('retail_sales_mom', 'series', note='社零当月同比'),
    SyncPlan('industrial_yoy', 'series', enabled=False, frozen=True, note='仅财经日历接口，已停更（2025-08）'),
    SyncPlan('exports_yoy', 'series', enabled=False, frozen=True, note='同上'),
    SyncPlan('stock_market_cap', 'split', note='交易所月度统计', gap_policy="periods"),
    SyncPlan('etf_shares', 'long', note='上交所份额；只补最近 8 周', backfill=etf_shares),
)
