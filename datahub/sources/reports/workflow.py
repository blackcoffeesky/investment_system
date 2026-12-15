"""Shared report selection and PDF publication, without provider knowledge."""
from collections.abc import Callable, Iterable
from dataclasses import asdict, replace
import json

import pandas as pd

from datahub.core.conn import database_path
from datahub.core.schema import REPORT_COLUMNS
from datahub.registration import FetchResult

from .originals import PdfInput, PdfTooLarge, ReportSource, _original, _publish_original
from .policy import Candidate, Decision, Policy, decide


def plan(candidates: Iterable[Candidate], policy: Policy) -> tuple[tuple[Candidate, Decision], ...]:
    unique: dict[tuple[str, str], Candidate] = {}
    for candidate in candidates:
        key = candidate.origin.source, candidate.origin.info_code
        current = unique.get(key)
        if current is None:
            unique[key] = candidate
        elif current.kind in ("stock", "ipo"):
            continue
        elif candidate.kind in ("stock", "ipo"):
            unique[key] = candidate
        elif (current.kind, current.industry, current.industry_code, current.industry_name,
              current.origin.date, current.origin.title, current.issue) != (
                  candidate.kind, candidate.industry, candidate.industry_code, candidate.industry_name,
                  candidate.origin.date, candidate.origin.title, candidate.issue):
            unique[key] = replace(current, issue="同一来源 ID 的列表分类或元数据冲突")
    return tuple((candidate, decide(candidate, policy)) for candidate in unique.values())


def execute(candidates: Iterable[Candidate], policy: Policy, download: Callable[[ReportSource], PdfInput],
            *, dry_run: bool = False) -> pd.DataFrame | FetchResult:
    decisions = plan(candidates, policy)
    if dry_run:
        preview = [{**asdict(candidate.origin), "kind": candidate.kind, "industry": candidate.industry,
                    "industry_code": candidate.industry_code, "industry_name": candidate.industry_name,
                    "provider_type": candidate.provider_type, "column": candidate.column,
                    "action": decision.action, "reason": decision.reason} for candidate, decision in decisions]
        return FetchResult([row for row in preview if row["action"] == "download"], (), listing_preview=preview)

    rows = []
    originals: dict[str, bytes] = {}
    warnings = []
    for candidate, decision in decisions:
        if decision.action != "download":
            continue
        origin = candidate.origin
        try:
            data, digest, name = _original(download(origin))
        except PdfTooLarge as exc:
            warnings.append(f"{origin.info_code}（{origin.date}）：{exc}")
            continue
        except Exception as exc:
            raise ValueError(f"研报 {origin.info_code} 下载失败：{exc}") from exc
        rows.append((digest, name, len(data), origin.date or None,
                     json.dumps([asdict(origin)], ensure_ascii=False)))
        originals.setdefault(name, data)

    if originals:
        db = database_path()
        for name, data in originals.items():
            _publish_original(db, name, data)
    batch = pd.DataFrame(rows, columns=REPORT_COLUMNS["report_original"])
    return FetchResult(batch, tuple(warnings)) if warnings else batch
