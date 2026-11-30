"""运维视角的数据健康清单（`datahub.fin.check.data_health`）。

固定日期 + 临时库，覆盖过去会被**静默跳过**的几类：空表、周频、事件表（SPARSE）、
按需源、冻结表——service 直接换函数时最容易把这些告警消掉。
"""

from __future__ import annotations

import sqlite3
import tempfile
from pathlib import Path

import pandas as pd

from datahub.fin.check import data_health

TODAY = "2026-11-30 16:00"      # 收盘后：`last_closed_trading_day` 才把当天算进来


def _db(rows: list[dict]) -> Path:
    """建一个只有 metadata 的临时库。"""
    d = tempfile.mkdtemp(prefix="health_")
    p = Path(d) / "t.sqlite"
    con = sqlite3.connect(p)
    con.execute("""CREATE TABLE metadata (
        name TEXT PRIMARY KEY, freq TEXT, lag_days INTEGER, end_date TEXT,
        kind TEXT, n_rows INTEGER)""")
    for r in rows:
        con.execute("INSERT INTO metadata VALUES (?,?,?,?,?,?)",
                    (r["name"], r.get("freq", "D"), r.get("lag_days", 0),
                     r.get("end_date", ""), r.get("kind", "single"), 1))
    con.commit()
    con.close()
    return p


def _by_table(rows: list[dict]) -> dict[str, dict]:
    return {r["table"]: r for r in rows}


def test_daily_table_in_grace_is_watch_not_alarm():
    """今天的数据还没抓：`watch`（落后但没超宽限），不是 `alarm`。"""
    db = _db([{"name": "stock_daily", "freq": "D", "lag_days": 0,
               "end_date": "2026-11-27"}])
    r = _by_table(data_health(TODAY, path=db))["stock_daily"]
    assert r["stale"] is True and r["overdue"] is False, r
    assert r["level"] == "watch", r


def test_daily_table_far_behind_alarms():
    """日频：落后超过 2 个交易日才算逾期（当天还没跑不算）。"""
    db = _db([{"name": "stock_daily", "freq": "D", "lag_days": 0,
               "end_date": "2026-11-25"}])
    r = _by_table(data_health(TODAY, path=db))["stock_daily"]
    assert r["level"] == "alarm" and r["overdue"] is True, r


def test_daily_table_two_business_days_behind_is_not_overdue():
    db = _db([{"name": "stock_daily", "freq": "D", "lag_days": 0,
               "end_date": "2026-11-26"}])
    r = _by_table(data_health(TODAY, path=db))["stock_daily"]
    assert r["overdue"] is False and r["level"] == "watch", r


def test_grace_uses_lag_days_strictly_greater():
    """`expect + lag` 当天不算逾期（发布日晚入库是正常的）。"""
    db = _db([{"name": "cb_holdings", "freq": "Q", "lag_days": 45,
               "end_date": "2026-06-30"}])   # expect=2026-09-30，+45 天 = 11-14
    assert _by_table(data_health("2026-11-14 16:00", path=db))["cb_holdings"]["level"] == "watch"
    assert _by_table(data_health("2026-11-15 16:00", path=db))["cb_holdings"]["level"] == "alarm"


def test_weekly_is_judged_not_skipped():
    """旧 `freshness()` 对 W 直接跳过；运维视角必须判。"""
    db = _db([{"name": "some_weekly", "freq": "W", "lag_days": 0,
               "end_date": "2026-10-01"}])
    r = _by_table(data_health(TODAY, path=db))["some_weekly"]
    assert r["expect"] == "2026-11-29", r
    assert r["stale"] is True, r
    # 周频再多给一周（源可能整周延后）：10-01 落后一个多月，必定逾期
    assert r["level"] == "alarm", r


def test_sparse_uses_max_age():
    db = _db([{"name": "shares_history", "freq": "SPARSE", "lag_days": 0,
               "end_date": "2026-06-01"}])
    r = _by_table(data_health(TODAY, path=db))["shares_history"]
    assert r["stale"] is True and r["level"] == "alarm", r
    assert "SPARSE" in r["text"] or "没有新增" in r["text"], r


def test_empty_table_is_reported_not_skipped():
    """空表以前被静默跳过（告警消失）；现在必须是 alarm + 原因。"""
    db = _db([{"name": "brand_new", "freq": "D", "lag_days": 0, "end_date": ""}])
    r = _by_table(data_health(TODAY, path=db))["brand_new"]
    assert r["empty"] is True and r["level"] == "alarm", r
    assert "还没有数据" in r["text"], r


def test_frozen_table_is_ok_with_reason():
    """有意停更的表不报，但要说明为什么（不能静默）。"""
    db = _db([{"name": "exports_yoy", "freq": "M", "lag_days": 13,
               "end_date": "2025-08-31"}])
    r = _by_table(data_health(TODAY, path=db))["exports_yoy"]
    assert r["category"] == "frozen" and r["level"] == "ok", r
    assert "有意停更" in r["text"], r


def test_static_and_eav_have_no_date_axis():
    db = _db([{"name": "some_static", "kind": "static"},
              {"name": "finances", "kind": "eav"}])
    rows = _by_table(data_health(TODAY, path=db))
    assert rows["some_static"]["category"] == "static"
    assert rows["some_static"]["level"] == "ok"
    assert rows["finances"]["category"] == "eav"


def test_manual_table_carries_intake_hint():
    db = _db([{"name": "cb_holdings", "freq": "Q", "lag_days": 45,
               "end_date": "2026-03-31"}])
    r = _by_table(data_health(TODAY, path=db))["cb_holdings"]
    assert r["category"] == "manual" and r["level"] == "alarm", r
    assert "intake" in r["text"], r


def test_intake_table_without_metadata_is_alarm():
    """登记在 intake 但库里没有这张表：必须报，不能当作"不存在"。"""
    db = _db([])
    rows = _by_table(data_health(TODAY, path=db))
    assert rows["cb_holdings"]["missing_meta"] is True, rows.get("cb_holdings")
    assert rows["cb_holdings"]["level"] == "alarm"


def test_unknown_freq_is_not_silently_alarmed():
    r = None
    db = _db([{"name": "weird", "freq": "XYZ", "lag_days": 0,
               "end_date": "2026-01-01"}])
    r = _by_table(data_health(TODAY, path=db))["weird"]
    assert r["level"] == "ok", r
    assert "没有'该有'的定义" in r["text"], r

# ---------------------------------------------------------------- 监控范围（缺口 1）
def test_auto_source_missing_metadata_is_reported():
    """源登记了、库里的 metadata 没有：必须报（否则抓取失败也没人知道）。"""
    db = _db([])
    rows = _by_table(data_health(TODAY, path=db))
    r = rows.get("stock_daily")
    assert r is not None, "自动源缺 metadata 时必须进入监控范围"
    assert r["category"] == "auto" and r["missing_meta"] is True, r
    assert r["level"] == "alarm", r


def test_on_demand_source_missing_metadata_is_reported():
    db = _db([])
    r = _by_table(data_health(TODAY, path=db))["shares_history"]
    assert r["category"] == "on_demand" and r["missing_meta"] is True, r
    assert r["level"] == "alarm", r


def test_frozen_source_missing_metadata_does_not_alarm():
    """冻结源缺 metadata 也不能误报——它本来就不抓。"""
    db = _db([])
    r = _by_table(data_health(TODAY, path=db))["exports_yoy"]
    assert r["category"] == "frozen" and r["level"] == "ok", r


# ---------------------------------------------------------------- 交易日（缺口 2）
def test_daily_overdue_uses_exchange_calendar_not_weekdays():
    """跨国庆/春节这类休市期，不能用"周一到周五"当交易日。

    2026-10-01 起是长假：从 09-30 到 10-09 只有 2 个交易日，
    按 `bdate_range` 会算成 7 个 → 误报逾期。
    """
    db = _db([{"name": "stock_daily", "freq": "D", "lag_days": 0,
               "end_date": "2026-09-30"}])
    r = _by_table(data_health("2026-10-09 16:00", path=db))["stock_daily"]
    assert r["overdue"] is False, r 


def test_daily_grace_converts_calendar_lag_to_trading_days():
    """`lag_days` 是日历天；余量按交易日算。lag=7 → 允许约 7 个交易日。"""
    db = _db([{"name": "x", "freq": "D", "lag_days": 7,
               "end_date": "2026-11-16"}])
    rows = _by_table(data_health("2026-11-30 16:00", path=db))
    r = rows["x"]
    # 11-17..11-30 共 10 个交易日 > 7*5/7+2=7 → 逾期
    assert r["overdue"] is True, r
