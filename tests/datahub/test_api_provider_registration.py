"""统一注册的 API 可投影到日更，导入许可独立校验。"""

from dataclasses import replace
from unittest.mock import Mock

from datahub.intake import IntakeError, run_source
from datahub.registration import load_registry


def test_all_scheduled_api_sources_project_without_opening_unconfigured_intake():
    registry = load_registry()
    scheduled = {source.id: (dataset, rule) for source, dataset, rule in registry.scheduled_sources()}
    assert len(scheduled) == 31
    assert all(dataset.validate and dataset.write_table for dataset, _ in scheduled.values())
    assert list(scheduled)[25:29] == [
        "gold_cpi_surprise", "etf_shares", "company", "stock_daily",
    ]
    assert all(key not in registry.sources for key in ("equity_fin_monthly", "insider_net"))
    assert set(registry.intake_datasets()) == {
        "vix", "cn_money", "gold_etf_holdings", "cb_holdings", "equity_fin_monthly", "insider_net",
    }

    for source_id in ("company", "stock_daily"):
        fetch = Mock()
        sources = {**registry.sources, source_id: replace(registry.sources[source_id], fetch=fetch)}
        try:
            run_source(source_id, "business", params={}, mode="commit",
                       registry=replace(registry, sources=sources))
        except IntakeError as exc:
            assert exc.stage == "validate"
        else:
            raise AssertionError(f"scheduled-only {source_id} source was accepted for intake")
        fetch.assert_not_called()


def test_scheduled_registration_requires_a_daily_writer():
    from datahub.registration import BUSINESS_TARGET, Schedule, scheduled

    fetch = Mock()
    dataset, source = scheduled("probe", ("probe",), fetch, Schedule("series"))
    try:
        load_registry(datasets=(dataset,), sources=(source,))
    except ValueError as exc:
        assert "probe" in str(exc) and "日更写入契约" in str(exc)
    else:
        raise AssertionError("accepted a scheduled source without a daily writer")
    fetch.assert_not_called()
