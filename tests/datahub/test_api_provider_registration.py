"""统一注册的 API 可投影到日更，导入许可独立校验。"""

from dataclasses import replace
from unittest.mock import Mock

from datahub.fin.sources import SOURCES
from datahub.intake import IntakeError, run_source
from datahub.registration import load_registry


def test_all_scheduled_api_sources_project_without_opening_unconfigured_intake():
    registry = load_registry()
    scheduled = {
        "|".join(registry.datasets[source.dataset].tables): source
        for source in registry.sources.values() if source.schedule is not None
    }
    legacy = {entry.table: entry for entry in SOURCES if entry.kind == "auto"}
    assert scheduled.keys() == legacy.keys()
    assert len(scheduled) == 31
    for table, source in scheduled.items():
        assert source.schedule is not None
        assert legacy[table].func is source.fetch
        assert legacy[table].params == source.params
        for field in ("shape", "enabled", "frozen", "min_interval_days", "declares_unchanged", "note"):
            assert getattr(legacy[table], field) == getattr(source.schedule, field)
    assert {entry.id for entry in registry.datasets.values() if entry.inputs} == {
        "vix", "cn_money", "gold_etf_holdings",
    }

    fetch = Mock()
    sources = {**registry.sources, "company": replace(registry.sources["company"], fetch=fetch)}
    try:
        run_source("company", "business", params={}, mode="commit",
                   registry=replace(registry, sources=sources))
    except IntakeError as exc:
        assert exc.stage == "validate"
    else:
        raise AssertionError("scheduled-only company source was accepted for intake")
    fetch.assert_not_called()
