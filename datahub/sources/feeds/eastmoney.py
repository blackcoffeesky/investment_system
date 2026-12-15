"""Current Eastmoney market consensus. The endpoint has no point-in-time API."""

from datetime import date, datetime
from math import isfinite
import re
import sqlite3
import sys
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from datahub.core.read import LONG_SCHEMAS
from datahub.core.write import write_long
from datahub.registration import BUSINESS_TARGET, Dataset, SyncPlan, provider_source

TABLE = "stock_consensus"
URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
REPORT = "RPT_WEB_RESPREDICT"
PAGE_SIZE = 500
MIN_ROWS, MAX_ROWS = 1000, 10000
SHANGHAI = ZoneInfo("Asia/Shanghai")
CODE = re.compile(r"[0-9]{6}")
COUNTS = {"org_num": "RATING_ORG_NUM", "rating_buy": "RATING_BUY_NUM", "rating_add": "RATING_ADD_NUM",
          "rating_neutral": "RATING_NEUTRAL_NUM", "rating_reduce": "RATING_REDUCE_NUM",
          "rating_sale": "RATING_SALE_NUM", "long_num": "RATING_LONG_NUM"}
AIMS = {"aim_low": "DEC_AIMPRICEMIN", "aim_high": "DEC_AIMPRICEMAX"}
COLUMNS = tuple(LONG_SCHEMAS[TABLE])
COMPARE = tuple(k for k in COLUMNS if k != "observed_at")


def _now():
    return datetime.now(SHANGHAI)


def _null(value):
    return value is None or (isinstance(value, str) and not value.strip())


def _string(value, key, *, required=False):
    if _null(value):
        if required:
            raise ValueError(f"{key} 缺失")
        return None
    if not isinstance(value, str):
        raise ValueError(f"{key} 不是字符串")
    return value.strip()


def _integer(value, key, *, required=False):
    if _null(value) and not required:
        return None
    if type(value) is int:
        n = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value.strip()):
        n = int(value)
    else:
        raise ValueError(f"{key} 不是非负整数")
    if not 0 <= n <= 2_147_483_647:
        raise ValueError(f"{key} 整数越界")
    return n


def _number(value, key):
    if _null(value):
        return None
    if type(value) not in {int, float, str} or (isinstance(value, str) and not re.fullmatch(
            r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value.strip())):
        raise ValueError(f"{key} 不是有效数值")
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{key} 不是有效数值") from exc
    if not isfinite(n):
        raise ValueError(f"{key} 数值非有限")
    return n


def _normalize(row):
    code = row["SECURITY_CODE"]
    secucode = row["SECUCODE"]
    if not isinstance(code, str) or not CODE.fullmatch(code) or not isinstance(secucode, str):
        raise ValueError("证券代码格式不合法")
    prefix, sep, exchange = secucode.partition(".")
    market_prefixes = {"SH": ("6",), "SZ": ("0", "3"), "BJ": ("4", "8", "9")}
    if not sep or prefix != code or not code.startswith(market_prefixes.get(exchange, ())):
        raise ValueError(f"证券及市场代码冲突：{code!r} / {secucode!r}")
    result = dict(
        code=code, exchange=exchange, name=_string(row["SECURITY_NAME_ABBR"], "证券名", required=True),
        industry=_string(row["INDUSTRY_BOARD"], "行业"), is_active=1,
    )
    result.update({field: _integer(row[key], key, required=field == "org_num")
                   for field, key in COUNTS.items()})
    results_years = []
    for slot in range(1, 5):
        year = _integer(row[f"YEAR{slot}"], f"YEAR{slot}")
        mark = _string(row[f"YEAR_MARK{slot}"], f"YEAR_MARK{slot}")
        value = _number(row[f"EPS{slot}"], f"EPS{slot}")
        if ((year is None and (mark is not None or value is not None))
                or (year is not None and (not 1900 <= year <= 2200 or mark not in {"A", "E"}))):
            raise ValueError(f"{code}：EPS 必须与对应年度和 A/E 标记配对")
        if year is not None:
            results_years.append(year)
        result.update({f"year{slot}": year, f"year_mark{slot}": mark, f"eps{slot}": value})
    if results_years != sorted(set(results_years)):
        raise ValueError(f"{code}：预测年度重复或未按序")
    result.update({field: _number(row[key], key) for field, key in AIMS.items()})
    low, high = result["aim_low"], result["aim_high"]
    if low is not None and high is not None and low > high:
        raise ValueError(f"{code}：目标价下限大于上限")
    return result


def _collect(get_page):
    expected = None
    output = []
    last = ""
    page = 1
    while expected is None or page <= expected[1]:
        payload = get_page(page)
        if not isinstance(payload, dict) or payload.get("success") is not True or payload.get("code") != 0:
            raise ValueError(f"东方财富第 {page} 页未返回成功响应")
        obj = payload.get("result")
        if not isinstance(obj, dict):
            raise ValueError(f"东方财富第 {page} 页缺少 result")
        count, pages, rows = obj.get("count"), obj.get("pages"), obj.get("data")
        if (type(count) is not int or not MIN_ROWS <= count <= MAX_ROWS
                or type(pages) is not int or pages != (count + PAGE_SIZE - 1) // PAGE_SIZE):
            raise ValueError(f"东方财富响应规模异常：count={count}, pages={pages}")
        if expected is None:
            expected = (count, pages)
        elif expected != (count, pages):
            raise ValueError("东方财富分页期间总数发生变化")
        wanted = min(PAGE_SIZE, count - (page - 1) * PAGE_SIZE)
        if not isinstance(rows, list) or len(rows) != wanted:
            raise ValueError(f"东方财富第 {page} 页实际行数不等于预期 {wanted}")
        for raw in rows:
            if not isinstance(raw, dict):
                raise ValueError(f"东方财富第 {page} 页证券行无效")
            row = _normalize(raw)
            if row["code"] <= last:
                raise ValueError(f"东方财富证券排序或分页重复：{last} / {row['code']}")
            last = row["code"]
            output.append(row)
        page += 1
    if expected is None or len(output) != expected[0]:
        raise ValueError("东方财富唯一证券数量与声明不一致")
    return output


def fetch(*, start: str, end: str, table: str) -> pd.DataFrame:
    """Capture one current snapshot; earlier start in a regular retry is not a backfill."""
    today = _now().date()
    if table != TABLE or date.fromisoformat(start) > date.fromisoformat(end) or date.fromisoformat(end) != today:
        raise ValueError("东方财富一致预期仅支持当前上海业务日，不支持历史或未来快照")
    with requests.Session() as session:
        session.headers.update({"User-Agent": "Mozilla/5.0", "Referer": "https://data.eastmoney.com/report/"})

        def page(number):
            response = session.get(URL, params={
                "reportName": REPORT, "columns": "ALL", "pageNumber": number, "pageSize": PAGE_SIZE,
                "sortColumns": "SECURITY_CODE", "sortTypes": 1,
            }, timeout=(8, 30))
            response.raise_for_status()
            return response.json()

        rows = _collect(page)
    observed = _now()
    if observed.date() != today:
        raise ValueError("东方财富分页跨越上海自然日，请在新业务日重新获取")
    stamp = observed.isoformat(timespec="microseconds")
    return pd.DataFrame([dict(row, date=today.isoformat(), observed_at=stamp) for row in rows], dtype=object)


def validate(frame):
    if not isinstance(frame, pd.DataFrame) or frame.empty or set(frame) != {"code", "date", *COLUMNS}:
        raise ValueError("一致预期需要完整、非空的标准快照")
    if (frame["code"].duplicated().any() or frame["date"].nunique(dropna=False) != 1
            or frame["observed_at"].nunique(dropna=False) != 1):
        raise ValueError("一致预期快照有重复证券或不同观察时点")
    observed = datetime.fromisoformat(frame["observed_at"].iloc[0])
    if observed.utcoffset() is None or observed.astimezone(SHANGHAI).date().isoformat() != frame["date"].iloc[0]:
        raise ValueError("一致预期观察时间与上海日期不一致")
    return frame


def differences(con: sqlite3.Connection | None, frames):
    frame = frames[TABLE]
    if con is None or not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
        return frames
    fields = ",".join('s."'+name+'"' for name in COMPARE)
    last = con.execute(
        f"""SELECT s.code,s.observed_at,{fields} FROM stock_consensus s
            JOIN (SELECT code,MAX(date) AS date FROM stock_consensus GROUP BY code) v
            ON v.code=s.code AND v.date=s.date"""
    ).fetchall()
    previous = {row[0]: tuple(row)[2:] for row in last}
    current_at = datetime.fromisoformat(frame["observed_at"].iloc[0])
    if any(datetime.fromisoformat(row[1]) > current_at for row in last):
        raise ValueError("一致预期观察早于库中状态，拒绝覆盖新值")
    missing = previous.keys() - set(frame["code"])
    if missing:
        if len(frame) * 4 < len(previous) * 3:
            raise ValueError(f"一致预期覆盖骤降（{len(previous)} → {len(frame)}），拒绝写入")
        print(f"[一致预期] {len(missing)} 只历史证券未在本次清单出现；保留历史状态，不推断退出", file=sys.stderr)
    changes = []
    for row in frame[["code", *COMPARE]].itertuples(index=False, name=None):
        code, *values = row
        current = tuple(None if pd.isna(value) else value for value in values)
        changes.append(previous.get(code) != current)
    return {TABLE: frame.loc[changes].reset_index(drop=True)}


DATASET = Dataset(TABLE, (BUSINESS_TARGET,), (TABLE,), validate, differences,
                  inputs=("standard",), write_table=write_long, difference_modes=("daily",))
DECLARATIONS = (provider_source(TABLE, (TABLE,), fetch, dataset=DATASET),)
PLANS = (SyncPlan(TABLE, "long", min_interval_days=0, freshness_from_sync=True,
                  note="东方财富一致预期；当前覆盖全量采集，按状态变化存储；不支持回填"),)
