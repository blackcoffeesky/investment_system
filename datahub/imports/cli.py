"""手工数据接入 CLI。

    python -m datahub.fin.intake wgc D:\\cache\\EdgeDownload\\1793522742.xlsx
    python -m datahub.fin.intake wgc <file> --load      # 解析后写入数据库

clean CSV 保存新增和修订。WGC 文件使用注册导入流程，`--load` 提交数据与
metadata 后写出 CSV。提交后 CSV 写出失败时返回退出码 3。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import NamedTuple

import pandas as pd

from datahub.imports.catalog import IntakeSource, SOURCES
from datahub.intake import IntakeError, submit
from datahub.registration import BUSINESS_TARGET, Registry

CLEAN_DIR = Path(__file__).resolve().parent / "exports"
COMMITTED_ARTIFACT_FAILED = 3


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


def run_report(key: str, raw: str, load: bool = False, dry_run: bool = False, *,
               kind: str = "raw", origin: str = "manual_cli",
               registry: Registry | None = None) -> RegisteredRun:
    src = SOURCES.get(key)
    if src is None:
        print(f"未知数据源：{key}；可用：{', '.join(SOURCES)}", file=sys.stderr)
        return RegisteredRun(2)
    path = Path(raw)
    if not path.exists():
        print(f"文件不存在：{path}", file=sys.stderr)
        return RegisteredRun(2)
    if kind not in src.inputs:
        print(f"数据源 {key} 不接受 {kind} 输入", file=sys.stderr)
        return RegisteredRun(2)
    return run_registered(src, path, load=load, dry_run=dry_run, kind=kind,
                          origin=origin, registry=registry)


def run(key: str, raw: str, load: bool = False, dry_run: bool = False, *,
        kind: str = "raw", origin: str = "manual_cli",
        registry: Registry | None = None) -> int:
    return run_report(key, raw, load, dry_run, kind=kind, origin=origin, registry=registry).code


def main(argv: list[str] | None = None, *, origin: str = "manual_cli") -> int:
    ap = argparse.ArgumentParser(prog="python -m datahub.imports")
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
