"""统一注册的 API 可投影到日更，导入许可独立校验。"""

from dataclasses import replace
from unittest.mock import Mock

from datahub.intake import IntakeError, run_source
from datahub.registration import load_registry


def test_all_scheduled_api_sources_project_without_opening_unconfigured_intake():
    registry = load_registry()
    scheduled = {source.id: (dataset, rule) for source, dataset, rule in registry.scheduled_sources()}
    assert len(scheduled) == 33
    assert list(scheduled)[25:31] == [
        "gold_cpi_surprise", "equity_fin_monthly", "insider_net", "etf_shares", "company", "stock_daily",
    ]
    assert all(registry.sources[key].method == "file" for key in ("equity_fin_monthly", "insider_net"))
    assert {entry.id for entry in registry.datasets.values() if entry.inputs} == {
        "vix", "cn_money", "gold_etf_holdings", "cb_holdings", "equity_fin_monthly", "insider_net",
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
