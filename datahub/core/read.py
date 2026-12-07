"""金融数据的读接口。

    from datahub.core.read import read

    read("vix")                        # single → Series
    read("csi_all")                    # multi  → DataFrame
    read("csi_all", column="close")    # multi  → Series
    read_many(["vix", "usdcny"])       # 多个 single → DataFrame
    metadata()                         # 元数据（含 kind / columns / lag_days）
    run_check()                        # 完整性检查
"""

from __future__ import annotations

from hashlib import sha256 as hash_pdf
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pandas as pd

from datahub.core.conn import connect, connection, database_path
from datahub.core.schema import REPORT_COLUMNS, REPORT_INTERNAL_TABLES, legacy_reports


def _conn(path: Path | None = None) -> sqlite3.Connection:
    p = database_path(path)
    if not p.exists():
        raise FileNotFoundError(
            f"没有 datahub 数据库：{p}；先运行 python -m datahub.sync")
    return connect(p, timeout=15, readonly=True)


def tables(path: Path | None = None) -> list[str]:
    """金融表 = metadata 里登记过的表。

    不再扫 sqlite_master：ops_* 不进 metadata，自然不在这里出现，
    调用方（check / update）也不用维护排除名单。
    """
    with closing(_conn(path)) as con:
        rows = con.execute("SELECT name FROM metadata ORDER BY name").fetchall()
    return [r["name"] for r in rows if r["name"] not in REPORT_INTERNAL_TABLES]


def metadata(path: Path | None = None) -> pd.DataFrame:
    with closing(_conn(path)) as con:
        rows = pd.read_sql("SELECT * FROM metadata ORDER BY name", con)
        return rows.loc[~rows["name"].isin(REPORT_INTERNAL_TABLES)].reset_index(drop=True)


def kind_of(name: str, path: Path | None = None) -> str:
    """表的形态。

    **登记表第一优先，`metadata.kind` 只是缓存**：
    老库里的 `kind` 可能是上个版本猜出来的（如 `finances` 被猜成 `multi`），
    而纠正逻辑跑在 `update` 路径里——只要没跑过 `update`，`check` 就会
    拿着旧值去 `read`，直接 `DatabaseError` 把 `validate` 卡死。
    """
    from datahub.core.schema import EAV_TABLES

    spec = EAV_TABLES.get(name)
    if spec is not None:
        return "eav"
    with closing(_conn(path)) as con:
        row = con.execute("SELECT kind FROM metadata WHERE name=?", (name,)).fetchone()
    return (row["kind"] if row else None) or "single"


def read(name: str, *, column: str | None = None,
         start: str | None = None, end: str | None = None,
         codes: list[str] | None = None,
         path: Path | None = None, sha256: str | None = None, parser_id: str | None = None,
         parser_version: str | None = None, page: int | None = None):
    """按 kind 分派：single → Series；multi → DataFrame（或指定 column 取 Series）。

    `codes` 只对 **long** 表有意义（下推到 SQL 的 `WHERE code IN (...)`）；
    打到其它 kind 上会**打一行警告并忽略**——不能静默忽略，否则调用方会以为筛过了。
    """
    if name in REPORT_COLUMNS:
        with connection(path, readonly=True) as con:
            cursor = _report_rows(con, name, sha256, parser_id=parser_id,
                                  parser_version=parser_version, page=page, start=start, end=end,
                                  column=column)
            return pd.DataFrame.from_records(cursor.fetchall(),
                                             columns=[field[0] for field in cursor.description])
    if any(value is not None for value in (sha256, parser_id, parser_version, page)):
        raise ValueError("研报键筛选仅适用于研报表")
    k = kind_of(name, path)
    if k == "eav":
        raise ValueError(
            f"{name!r} 是 **EAV** 表（登记在 `datahub.core.schema.EAV_TABLES`），"
            f"没有 `code`/`date` 轴，不能用 read()/read_long() 读。\n"
            f"  按实体+期间取：SELECT * FROM {name} WHERE thscode=? AND report=?"
            f"\n  看覆盖度：`python -m datahub.check` 会给它单独一行")
    if k == "long":
        return read_long(name, start=start, end=end, codes=codes, path=path)
    if k == "static":
        return read_static(name, codes=codes, path=path)
    if codes:
        import sys

        print(f"[datahub] read({name!r}) 是 {k} 表，不支持 codes 过滤（已忽略）；"
              f"要按标的筛请用 long 表", file=sys.stderr)

    cond, args = [], []
    if start:
        cond.append("date >= ?")
        args.append(str(start))
    if end:
        cond.append("date <= ?")
        args.append(str(end))
    where = (" WHERE " + " AND ".join(cond)) if cond else ""

    with closing(_conn(path)) as con:
        df = pd.read_sql(f'SELECT * FROM "{name}"{where} ORDER BY date', con, params=args)

    if df.empty:
        return pd.Series(dtype=float, name=name) if k == "single" else df

    df["date"] = pd.to_datetime(df["date"])
    df = df.set_index("date")

    if k == "single":
        return df["value"].astype(float).rename(name)
    if column is not None:
        if column not in df.columns:
            raise KeyError(f"{name} 没有列 {column!r}；可用：{list(df.columns)}")
        return df[column].astype(float).rename(f"{name}.{column}")
    return df.astype(float)


def read_many(names: list[str], start: str | None = None,
              end: str | None = None, path: Path | None = None) -> pd.DataFrame:
    """多个 single 序列 → 一个 DataFrame（按日期外连接）。"""
    cols = {}
    for n in names:
        s = read(n, start=start, end=end, path=path)
        if isinstance(s, pd.Series) and len(s):
            cols[n] = s
    return pd.DataFrame(cols).sort_index() if cols else pd.DataFrame()


# ======================================================================
# 四种表结构的解析
# ======================================================================
# single : date, value
# multi  : date, 列…（列名是写死的，如 csi_all 的 open/close）
# long   : code, date, 字段…（标的是数据不是结构，股票五千只不能一列一只）
# static : code, 字段…（一个标的一行，没有日期轴）
#
# 为什么还留这两份 schema：`metadata` 里只有列名、没有**类型**，
# 而建表需要类型（REAL / TEXT）。所以类型表跟读接口放一起，仍然只有一处。

LONG_SCHEMAS: dict[str, dict[str, str]] = {
    # A 股日 K（未复权，复权因子在 adj_factor 里）
    "stock_daily": {
        "open": "REAL", "high": "REAL", "low": "REAL", "close": "REAL",
        "volume": "REAL",       # 成交量（股）
        "turnover": "REAL",     # 成交额（元）
    },
    # 除权除息事件：每股分红/送股/配股（dividend 表已并入这里，
    # 多了 report_end/plan 两列；数值一律以本表的 Fuyao 合计为准）
    "adj_factor": {
        "dividend": "REAL",     # 每股现金分红（税前，合计）
        "bonus": "REAL",        # 每股送股比例
        "allot_ratio": "REAL",  # 配股比例
        "allot_price": "REAL",  # 配股价格
        "report_end": "TEXT",   # 所属报告期 YYYY-MM-DD（原 dividend 表，可空）
        "plan": "TEXT",         # 原始方案文案，如「10派280.242元」（原 dividend 表，可空）
    },
    # ETF 份额（原 multi 表，改 long 以便随时加基金）
    "etf_shares": {"shares": "REAL"},
    # 股本变动：每次增发/回购注销/送转插一行，市值按日期向前填
    "shares_history": {
        # 一行 = 一笔股本变动事件（巨潮）。`event_code` = 变动原因编码（如 015011），
        # `event_type` = 中文原因（如 转增）。**没有 `kind` 列**：
        # 每行都是事件；所谓"当期快照"就是**最后一笔事件**，不需要单独的行类型。
        "event_code": "TEXT",
        "event_type": "TEXT",
        "delta_total": "REAL",
        "total_after": "REAL",
        "float_after": "REAL",
    },
    # 季频财报：报告期 + 披露日（用披露日算 lag，避免前视）

}

STATIC_SCHEMAS: dict[str, dict[str, str]] = {
    "company": {
        "name": "TEXT",
        "exchange": "TEXT",       # SH / SZ / BJ
        "board": "TEXT",          # 主板 / 创业板 / 科创板 / 北交所
        "list_date": "TEXT",
        "delist_date": "TEXT",
        "industry": "TEXT",
    },
}


def _long_columns(table: str) -> list[str]:
    if table not in LONG_SCHEMAS:
        raise KeyError(f"没有登记 long 表 {table!r}；可用：{sorted(LONG_SCHEMAS)}")
    return list(LONG_SCHEMAS[table])


def _static_columns(table: str) -> list[str]:
    if table not in STATIC_SCHEMAS:
        raise KeyError(f"没有登记 static 表 {table!r}；可用：{sorted(STATIC_SCHEMAS)}")
    return list(STATIC_SCHEMAS[table])


def read_long(table: str, *, start: str | None = None, end: str | None = None,
              codes: list[str] | None = None, columns: list[str] | None = None,
              path: Path | None = None) -> pd.DataFrame:
    """按条件读 long 表（不 pivot）。列：code, date, <字段…>。"""
    p = database_path(path)
    if not p.exists():
        raise FileNotFoundError(f"没有 datahub 数据库：{p}")
    cond, args = [], []
    if start:
        cond.append("date >= ?")
        args.append(str(start))
    if end:
        cond.append("date <= ?")
        args.append(str(end))
    if codes:
        cond.append(f"code IN ({','.join('?' * len(codes))})")
        args.extend(codes)
    where = (" WHERE " + " AND ".join(cond)) if cond else ""

    cols = ["code", "date"] + list(columns or _long_columns(table))
    with closing(sqlite3.connect(str(p), timeout=30)) as con:
        df = pd.read_sql(
            f'SELECT {", ".join(cols)} FROM "{table}"{where} ORDER BY date, code',
            con, params=args)
    if len(df):
        df["date"] = pd.to_datetime(df["date"])
    return df


def read_static(table: str, codes: list[str] | None = None,
                path: Path | None = None) -> pd.DataFrame:
    """读 static 表（一个标的一行）。"""
    p = database_path(path)
    cond, args = "", []
    if codes:
        cond = f" WHERE code IN ({','.join('?' * len(codes))})"
        args = list(codes)
    with closing(sqlite3.connect(str(p), timeout=30)) as con:
        return pd.read_sql(f'SELECT * FROM "{table}"{cond} ORDER BY code', con,
                           params=args)


def pivot(df: pd.DataFrame, value: str = "close", *, keep_missing: bool = False) -> pd.DataFrame:
    """long → 宽表（日期 × 代码）。五千只全量 pivot 很占内存，先 codes= 过滤。"""
    if df.empty:
        return pd.DataFrame()
    wide = df.pivot_table(index="date", columns="code", values=value,
                          aggfunc="last", dropna=not keep_missing)
    return wide.sort_index()


def long_stats(table: str, path: Path | None = None) -> dict:
    """行数 / 标的数 / 日期范围——供 metadata 登记与 check 用。"""
    p = database_path(path)
    with sqlite3.connect(str(p), timeout=30) as con:
        row = con.execute(
            f'SELECT COUNT(*) n, COUNT(DISTINCT code) c, '
            f'MIN(date) s, MAX(date) e FROM "{table}"').fetchone()
    return {"n_rows": int(row[0]), "codes": int(row[1]),
            "start_date": row[2], "end_date": row[3]}


def static_stats(table: str, path: Path | None = None) -> dict:
    p = database_path(path)
    with sqlite3.connect(str(p), timeout=30) as con:
        n = con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
    return {"n_rows": int(n)}


def _report_rows(con: sqlite3.Connection, name: str, digest: str | None, *,
                 parser_id: str | None = None, parser_version: str | None = None,
                 page: int | None = None, start: str | None = None, end: str | None = None,
                 column: str | None = None):
    pages = name == "report_page"
    if page is not None and page < 1:
        raise ValueError("page numbers start at 1")
    if not pages and any(value is not None for value in (parser_id, parser_version, page)):
        raise ValueError("解析版本和页码仅用于 report_page")
    if column is not None and column not in REPORT_COLUMNS[name]:
        raise ValueError(f"未知研报列：{column}")
    fields = f"r.{column}" if column else "r.*"
    relation = f"{name} r"
    day = "r.published_date"
    if pages:
        relation += " LEFT JOIN report_original o ON o.sha256=r.sha256"
        day = "o.published_date"
    filters = [("r.sha256", "=", digest), (day, ">=", start), (day, "<=", end)]
    if pages:
        filters += [("r.parser_id", "=", parser_id), ("r.parser_version", "=", parser_version),
                    ("r.page_number", "=", page)]
    active = [(key, op, value) for key, op, value in filters if value is not None]
    where = " WHERE " + " AND ".join(f"{key} {op} ?" for key, op, _ in active) if active else ""
    ordering = "r.sha256, r.parser_id, r.parser_version, r.page_number" if pages else "r.sha256"
    return con.execute(f"SELECT {fields} FROM {relation}{where} ORDER BY {ordering}",
                       [value for _, _, value in active])


def query_report(db: Path, sha256: str, *, parser_id: str | None = None,
                 parser_version: str | None = None, page: int | None = None) -> dict | None:
    """Read an original and committed versions in a single SQLite snapshot."""
    if page is not None and page < 1:
        raise ValueError("page numbers start at 1")
    if not db.is_file():
        return None
    with connection(db, readonly=True) as con:
        con.execute("BEGIN")
        if con.execute("SELECT name FROM sqlite_master WHERE name='report_original'").fetchone() is None:
            return None
        if con.execute("SELECT 1 FROM report_original WHERE sha256=?", (sha256,)).fetchone() is None:
            return None
        if legacy_reports(con):
            sources = [dict(row) for row in con.execute(
                "SELECT source, info_code, title, org, date, url FROM report_source "
                "WHERE sha256=? ORDER BY source, info_code", (sha256,))]
            version_table = "report_parse"
        else:
            sources = json.loads(_report_rows(con, "report_original", sha256, column="origins").fetchone()[0])
            version_table = "report_page"
        versions = con.execute(
            f"""SELECT DISTINCT parser_id, parser_version, page_count FROM {version_table} WHERE sha256=?
               AND (? IS NULL OR parser_id=?) AND (? IS NULL OR parser_version=?)
               ORDER BY parser_id, parser_version""",
            (sha256, parser_id, parser_id, parser_version, parser_version),
        )
        results = []
        for version in versions:
            if version_table == "report_page":
                pages = _report_rows(con, "report_page", sha256, parser_id=version["parser_id"],
                                     parser_version=version["parser_version"], page=page)
            else:
                pages = con.execute(
                    """SELECT page_number, text, status FROM report_page
                       WHERE sha256=? AND parser_id=? AND parser_version=?
                       AND (? IS NULL OR page_number=?) ORDER BY page_number""",
                    (sha256, version["parser_id"], version["parser_version"], page, page),
                )
            results.append({**dict(version), "pages": [
                {key: row[key] for key in ("page_number", "text", "status")} for row in pages
            ]})
        return {"sha256": sha256, "sources": sources, "results": results}


def report_original_status(db: Path, directory: Path, digest: str) -> dict | None:
    """Check the actual file without changing the established report query shape."""
    if not db.is_file():
        return None
    with connection(db, readonly=True) as con:
        columns = con.execute("PRAGMA table_info(report_original)").fetchall()
        if not columns:
            return None
        legacy = legacy_reports(con)
        selection = "NULL, NULL" if legacy else "relative_path, size_bytes"
        row = con.execute(f"SELECT {selection} FROM report_original WHERE sha256=?", (digest,)).fetchone()
    if row is None:
        return None
    relative, size = row
    status = "pending"
    if relative is not None:
        if relative != f"{digest}.pdf":
            status = "invalid_path"
        else:
            path = directory / relative
            try:
                with path.open("rb") as pdf:
                    contents = pdf.read(size + 1)
                status = "available" if len(contents) == size and hash_pdf(contents).hexdigest() == digest else "hash_mismatch"
            except FileNotFoundError:
                status = "missing"
    return {"sha256": digest, "relative_path": relative, "size_bytes": size, "status": status}
