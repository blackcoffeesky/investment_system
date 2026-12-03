"""手工数据接入 CLI。

    python -m datahub.fin.intake wgc D:\\cache\\EdgeDownload\\1793522742.xlsx
    python -m datahub.fin.intake wgc <file> --load      # 解析后写入数据库

clean CSV 保存新增和修订。WGC ETF 使用注册导入流程，`--load` 提交数据与
metadata 后写出 CSV。提交后 CSV 写出失败时返回退出码 3。
"""

from __future__ import annotations

import argparse
import sys
from contextlib import closing
from pathlib import Path
from typing import NamedTuple

import pandas as pd

from datahub.core.conn import connect as _connect
from datahub.fin.intake.registry import IntakeSource, SOURCES
from datahub.core.schema import DATA_DDL
from datahub.fin.metadata_maintenance import ensure_metadata, refresh_metadata
from datahub.fin.intake.wgc_etf import KEY as WGC_ETF_KEY
from datahub.intake import IntakeError, submit
from datahub.registration import BUSINESS_TARGET, Registry

CLEAN_DIR = Path(__file__).resolve().parent / "clean"
COMMITTED_ARTIFACT_FAILED = 3


def _existing(table: str) -> pd.Series:
    try:
        import datahub.fin as fin
        if table not in fin.tables():
            return pd.Series(dtype=float)
        return fin.read(table)
    except Exception:  # noqa: BLE001
        return pd.Series(dtype=float)


def diff_to_write(new: pd.Series, old: pd.Series, tol: float = 1e-9) -> pd.Series:
    """只保留要写的行：库里没有的，或值变了（源的修订）。"""
    if old is None or len(old) == 0:
        return new
    old = old.reindex(new.index)
    changed = new.index[
        old.isna().to_numpy() | ((new.to_numpy() - old.to_numpy()) > tol) |
        ((old.to_numpy() - new.to_numpy()) > tol)
    ]
    return new.loc[changed]


class RegisteredRun(NamedTuple):
    code: int
    written: int = 0
    parsed: int = 0


def run_registered(src: IntakeSource, path: Path, *, load: bool, dry_run: bool,
                   kind: str, origin: str, registry: Registry | None) -> RegisteredRun:
    mode = "commit" if load and not dry_run else "preview"
    try:
        result = submit(src.table, BUSINESS_TARGET, kind=kind, content=path,
                        provenance={"origin": origin, "path": str(path)},
                        mode=mode, format="csv" if kind == "standard" else path.suffix,
                        registry=registry)
    except IntakeError as exc:
        print(f"导入失败（{exc.stage}）：{exc}", file=sys.stderr)
        return RegisteredRun(1)
    data = result.data
    assert isinstance(data, pd.DataFrame)
    changes = result.changes[src.table]
    print(f"源 {src.key} → 表 {src.table}（{src.freq}）")
    print(f"  解析出 {len(data)} 行：{data['date'].iloc[0].date()} ~ {data['date'].iloc[-1].date()}")
    print(f"  新增/修订 {len(changes)} 行" + ("" if len(changes) else "（库已是最新）"))
    for day, value in changes.tail(6).itertuples(index=False, name=None):
        print(f"    {day.date()}  {value:,.2f}")
    written = result.written[src.table]
    if dry_run or changes.empty:
        return RegisteredRun(0, written, len(data))
    if load:
        print(f"  已写入数据库 {src.table}（{written} 行）")
    clean_path = CLEAN_DIR / f"{src.table}.csv"
    out = changes.assign(date=changes["date"].dt.strftime("%Y-%m-%d"))
    try:
        CLEAN_DIR.mkdir(parents=True, exist_ok=True)
        out.to_csv(clean_path, index=False, encoding="utf-8-sig")
    except OSError as exc:
        print(f"  clean CSV 写出失败：{clean_path}：{exc}", file=sys.stderr)
        return RegisteredRun(COMMITTED_ARTIFACT_FAILED if load else 1, written, len(data))
    print(f"  写出 {clean_path}")
    if not load:
        print("  （未入库；加 --load 写入数据库）")
    return RegisteredRun(0, written, len(data))


def run(key: str, raw: str, load: bool = False, dry_run: bool = False, *,
        kind: str = "raw", origin: str = "manual_cli",
        registry: Registry | None = None) -> int:
    src = SOURCES.get(key)
    if src is None:
        print(f"未知数据源：{key}；可用：{', '.join(SOURCES)}", file=sys.stderr)
        return 2

    raw_path = Path(raw)
    if not raw_path.exists():
        print(f"文件不存在：{raw_path}", file=sys.stderr)
        return 2
    if key == WGC_ETF_KEY:
        return run_registered(src, raw_path, load=load, dry_run=dry_run,
                              kind=kind, origin=origin, registry=registry).code
    if kind != "raw":
        print(f"数据源 {key} 只接受原始输入", file=sys.stderr)
        return 2

    try:
        series = src.parser(raw_path)
    except Exception as e:  # noqa: BLE001
        print("\n解析失败。", file=sys.stderr)
        print(f"  {type(e).__name__}: {e}", file=sys.stderr)
        print("\n** raw 的结构可能变了 **：请对着 `intake/parsers/` 里的函数检查"
              "表名、表头、国家名是否还对得上。", file=sys.stderr)
        return 1

    if not isinstance(series, pd.Series) or not len(series):
        print("解析结果为空，检查 raw 是否选错了工作表/文件。", file=sys.stderr)
        return 1

    old = _existing(src.table)
    to_write = diff_to_write(series, old)

    print(f"源 {key} → 表 {src.table}（{src.freq}）")
    print(f"  解析出 {len(series)} 行：{series.index[0].date()} ~ {series.index[-1].date()}")
    print(f"  新增/修订 {len(to_write)} 行" + ("" if len(to_write) else "（库已是最新）"))
    for d, v in to_write.tail(6).items():
        print(f"    {d.date()}  {float(v):,.2f}")

    if dry_run or not len(to_write):
        return 0

    CLEAN_DIR.mkdir(parents=True, exist_ok=True)
    out = to_write.rename("value").rename_axis("date").reset_index()
    out["date"] = pd.to_datetime(out["date"]).dt.strftime("%Y-%m-%d")
    clean_path = CLEAN_DIR / f"{src.table}.csv"
    out.to_csv(clean_path, index=False, encoding="utf-8-sig")
    print(f"  写出 {clean_path}")

    if not load:
        print("  （未入库；加 --load 写入数据库）")
        return 0

    with closing(_connect()) as con:
        con.executescript(DATA_DDL)
        with con:
            con.execute("BEGIN")
            con.execute(f'CREATE TABLE IF NOT EXISTS "{src.table}" (date TEXT PRIMARY KEY, value REAL)')
            con.executemany(f'INSERT OR REPLACE INTO "{src.table}"(date, value) VALUES (?,?)',
                            [(str(d.date()), float(v)) for d, v in to_write.items()])
            con.execute(
                "INSERT OR IGNORE INTO metadata(name, display, freq, unit, start_date, end_date,"
                " n_rows, note, kind, columns, market, lag_days)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (src.table, src.table, src.freq, "吨", "", "", 0, src.note, "single", "", "NONE", 45))
            con.execute("UPDATE metadata SET freq=?, note=? WHERE name=?",
                        (src.freq, src.note, src.table))
            ensure_metadata(con, commit=False)
            refresh_metadata(con, commit=False)
    print(f"  已写入 {src.table}（{len(to_write)} 行）")
    return 0


def main(argv: list[str] | None = None, *, origin: str = "manual_cli") -> int:
    ap = argparse.ArgumentParser(prog="python -m datahub.fin.intake")
    ap.add_argument("source", help="数据源标识，如 wgc")
    ap.add_argument("raw", help="原始文件路径")
    ap.add_argument("--load", action="store_true", help="解析后写入数据库")
    ap.add_argument("--dry-run", action="store_true", help="只解析、不写 clean")
    ap.add_argument("--kind", choices=("raw", "standard"), default="raw",
                    help="输入类型（WGC ETF 可使用标准 CSV）")
    a = ap.parse_args(argv)
    return run(a.source, a.raw, load=a.load, dry_run=a.dry_run, kind=a.kind, origin=origin)


if __name__ == "__main__":
    raise SystemExit(main())
