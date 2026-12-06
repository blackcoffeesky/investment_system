"""Explicit small-batch acquisition for the registered Eastmoney source."""
import argparse
import json
from pathlib import Path
import sys

import requests

from datahub import intake, registration
from datahub.core.research import ReportSource
from datahub.sources.api.eastmoney_research import DECLARATION, report_source

MAX_REPORTS = 20


def _read_manifest(path: Path) -> list[ReportSource]:
    entries = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_REPORTS:
        raise ValueError(f"清单须包含 1 至 {MAX_REPORTS} 条研报")
    reports = []
    seen = set()
    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"清单第 {index} 项须为对象")
        fields = [entry.get(field, "") for field in ("info_code", "title", "org", "date")]
        if any(not isinstance(value, str) for value in fields):
            raise ValueError(f"清单第 {index} 项的 ID、标题、机构和日期须为字符串")
        code, title, org, date = fields
        origin = report_source(code, title=title, org=org, date=date)
        if not all(value.strip() for value in (title, org, date)):
            raise ValueError(f"清单第 {index} 项须提供标题、机构和发布日期")
        if code in seen:
            raise ValueError(f"清单含重复 ID：{code}")
        seen.add(code)
        reports.append(origin)
    return reports


def main(argv: list[str] | None = None) -> int:
    cli = argparse.ArgumentParser(prog="python -m datahub.research_fetch")
    cli.add_argument("--db", type=Path, required=True)
    cli.add_argument("--manifest", type=Path, required=True)
    cli.add_argument("--load", action="store_true", help="提交每份完整研报，默认预览差异")
    args = cli.parse_args(argv)
    try:
        reports = _read_manifest(args.manifest)
    except (OSError, ValueError) as exc:
        print(f"清单错误：{exc}", file=sys.stderr)
        return 2

    registry = registration.research_registry(args.db)
    source = registry.sources[DECLARATION.id]
    failures = 0
    for report in reports:
        outcome = {"info_code": report.info_code}
        try:
            payload = source.fetch(report, **source.params)
        except (requests.RequestException, ValueError) as exc:
            failures += 1
            outcome.update(stage="fetch", error=str(exc))
        else:
            try:
                result = intake.submit(
                    source.dataset, registration.RESEARCH_TARGET, kind=source.output,
                    content=payload, parser_id=source.parser_id, format="pdf",
                    mode="commit" if args.load else "preview", registry=registry,
                )
            except intake.IntakeError as exc:
                failures += 1
                outcome.update(stage=exc.stage, error=str(exc))
            else:
                assert isinstance(result.data, dict)
                outcome.update(
                    stage="commit" if args.load else "preview",
                    sha256=result.data["report_original"].iloc[0]["sha256"],
                    changes={table: len(frame) for table, frame in result.changes.items()},
                    committed=result.committed,
                )
        print(json.dumps(outcome, ensure_ascii=False))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
