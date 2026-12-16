"""Source-independent report classification and download decisions."""
from dataclasses import dataclass
from pathlib import Path
import tomllib
from typing import Literal
import unicodedata

from .originals import ReportSource

Kind = Literal["stock", "ipo", "industry", "market", "unknown"]
Action = Literal["download", "review", "skip"]


@dataclass(frozen=True)
class Candidate:
    origin: ReportSource
    kind: Kind
    industry: str = ""
    industry_code: str = ""
    industry_name: str = ""
    provider_type: str = ""
    column: str = ""
    issue: str = ""
    concept_issue: str = ""


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: str


@dataclass(frozen=True)
class Policy:
    industries: frozenset[str]
    # Theme fallback is only allowed for mapped, explicitly named broad classifications.
    industry_topics: dict[str, tuple[str, ...]]
    market_topics: tuple[str, ...]
    market_routine: tuple[str, ...]


def normalized(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def load_policy(path: Path | None = None) -> Policy:
    with (path if path is not None else Path(__file__).with_name("watchlist.toml")).open("rb") as file:
        raw = tomllib.load(file)

    def terms(values: object) -> tuple[str, ...]:
        if not isinstance(values, list) or any(not isinstance(value, str) or not normalized(value) for value in values):
            raise ValueError("研报筛选配置必须使用非空字符串列表")
        return tuple(normalized(value) for value in values)

    return Policy(
        frozenset(terms(raw["industries"])),
        {key: terms(values) for key, values in raw["industry_topics"].items()},
        terms(raw["market"]["topics"]),
        terms(raw["market"]["routine"]),
    )


def _match(title: str, phrases: tuple[str, ...]) -> str:
    return next((phrase for phrase in phrases if phrase in title), "")


def decide(candidate: Candidate, policy: Policy) -> Decision:
    if candidate.kind in ("stock", "ipo"):
        return Decision("skip", "个股或新股")
    if candidate.issue or candidate.kind == "unknown":
        return Decision("review", candidate.issue or "报告类型未知")
    title = normalized(candidate.origin.title)
    if candidate.kind == "industry":
        if not candidate.industry:
            return Decision("review", "行业未映射")
        if candidate.industry in policy.industries:
            return Decision("download", f"行业白名单：{candidate.industry}")
        if phrase := _match(title, policy.industry_topics.get(candidate.industry, ())):
            return Decision("download", f"行业专题：{phrase}")
        return Decision("skip", f"未命中关注行业或专题：{candidate.industry}")
    if _match(title, policy.market_routine):
        return Decision("skip", "宏观策略例行简报")
    if not title:
        return Decision("review", "缺少宏观策略标题")
    if phrase := _match(title, policy.market_topics):
        return Decision("download", f"宏观策略主题：{phrase}")
    return Decision("skip", "未命中宏观策略主题")
