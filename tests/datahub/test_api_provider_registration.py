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
    from datahub.registration import SyncPlan, provider_source

    fetch = Mock()
    dataset, source = provider_source("probe", ("probe",), fetch)
    try:
        load_registry(datasets=(dataset,), sources=(source,), plans=(SyncPlan("probe", "series"),))
    except ValueError as exc:
        assert "probe" in str(exc) and "日更写入契约" in str(exc)
    else:
        raise AssertionError("accepted a scheduled source without a daily writer")
    fetch.assert_not_called()


def test_plans_and_manual_tables_load_without_executor():
    import subprocess
    import sys

    subprocess.run([sys.executable, "-c", """
import sys
from datahub.registration import load_registry
registry = load_registry()
assert "vix" in registry.intake_datasets()
assert "vix" in registry.scheduled_tables(enabled_only=True)
assert registry.manual_tables() == {
    "equity_fin_monthly", "insider_net", "gold_etf_holdings", "cb_holdings"
}
assert not ({"datahub.update", "datahub.sync"} & sys.modules.keys())
"""], check=True)


def test_plan_references_and_duplicate_source_ids_are_validated():
    from datahub.registration import SyncPlan

    registry = load_registry()
    vix = registry.sources["vix"]
    dataset = registry.datasets[vix.dataset]
    for plans, detail in (
        ((SyncPlan("missing", "series"),), "未知来源"),
        ((registry.plans["vix"], registry.plans["vix"]), "重复"),
    ):
        try:
            load_registry(datasets=(dataset,), sources=(vix,), plans=plans)
        except ValueError as exc:
            assert detail in str(exc)
        else:
            raise AssertionError("accepted malformed plan")
