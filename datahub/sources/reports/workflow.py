"""Shared report selection and PDF publication, without provider knowledge."""
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import replace
import json

import pandas as pd

from datahub.core.conn import database_path
from datahub.core.schema import REPORT_COLUMNS
from datahub.registration import FetchResult

from .originals import PdfInput, PdfTooLarge, ReportSource, _original, _publish_original, source_fields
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
            *, dry_run: bool = False) -> FetchResult:
    decisions = plan(candidates, policy)
    actions = Counter(decision.action for _, decision in decisions)
    reasons = Counter(
        f"{decision.reason}（{candidate.industry_code or '?'} / {candidate.industry_name or '缺名称'}）"
        if decision.reason == "行业未映射" else decision.reason
        for candidate, decision in decisions if decision.action == "review"
    )
    major_reasons = dict(sorted(reasons.items(), key=lambda item: (-item[1], item[0]))[:8])
    other_reasons = actions["review"] - sum(major_reasons.values())
    if other_reasons:
        major_reasons["其他待确认原因"] = other_reasons
    stats: dict[str, int | dict[str, int]] = {
        "discovered": len(decisions), "allowed": actions["download"],
        "skipped": actions["skip"], "review": actions["review"], "review_reasons": major_reasons,
    }
    if dry_run:
        preview = [{**source_fields(candidate.origin), "kind": candidate.kind, "industry": candidate.industry,
                    "industry_code": candidate.industry_code, "industry_name": candidate.industry_name,
                    "provider_type": candidate.provider_type, "column": candidate.column,
                    "concept_issue": candidate.concept_issue, "action": decision.action, "reason": decision.reason} for candidate, decision in decisions]
        return FetchResult([row for row in preview if row["action"] == "download"], (),
                           listing_preview=preview, source_stats=stats)

    rows = []
    originals: dict[str, bytes] = {}
    warnings = []
    attempted = oversized = 0
    for candidate, decision in decisions:
        if decision.action != "download":
            continue
        origin = candidate.origin
        attempted += 1
        try:
            data, digest, name = _original(download(origin))
        except PdfTooLarge as exc:
            oversized += 1
            warnings.append(f"{origin.info_code}（{origin.date}）：{exc}")
            continue
        except Exception as exc:
            raise ValueError(f"研报 {origin.info_code} 下载失败：{exc}") from exc
        rows.append((digest, name, len(data), origin.date or None,
                     json.dumps([source_fields(origin)], ensure_ascii=False)))
        originals.setdefault(name, data)

    published = 0
    if originals:
        db = database_path()
        for name, data in originals.items():
            if _publish_original(db, name, data):
                published += 1
    stats.update({"pdf_attempted": attempted, "pdf_downloaded": len(rows),
                  "oversized": oversized, "files_published": published,
                  "files_reused": len(originals) - published})
    batch = pd.DataFrame(rows, columns=REPORT_COLUMNS["report_original"])
    return FetchResult(batch, tuple(warnings), source_stats=stats)
