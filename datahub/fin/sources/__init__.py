"""旧日更调度清单，按既有顺序投影统一来源声明。"""

from datahub.registration import api_declarations
from datahub.sources.base import Source, _with_prefix
from datahub.fin.sources.other import manual_table

__all__ = ["SOURCES", "Source"]


def _legacy_sources() -> list[Source]:
    sources = {}
    for dataset, declaration in api_declarations():
        schedule = declaration.schedule
        assert schedule is not None
        sources[declaration.id] = Source(
            "|".join(dataset.tables), declaration.fetch, dict(declaration.params),
            shape=schedule.shape, enabled=schedule.enabled, frozen=schedule.frozen,
            min_interval_days=schedule.min_interval_days, declares_unchanged=schedule.declares_unchanged,
            note=schedule.note,
        )
    sources.update(
        equity_fin_monthly=Source("equity_fin_monthly", manual_table, kind="manual", note="人行社融表解析后导出"),
        insider_net=Source("insider_net", manual_table, kind="manual", note="内部人净增持"),
    )
    ordered = [sources.pop(key) for key in _ORDER if key in sources]
    return ordered + list(sources.values())


_ORDER = (
    'shares_history', 'vix', 'usdcny', 'usd_index',
    'fed_rate', 'real_yield_10y', 'geopolitic_risk', 'world_tension',
    'xau_usd', 'csi_all', 'csi300', 'csi1000',
    'gold_cny', 'gold_open_interest', 'gold_cot_net_long', 'margin_balance',
    'cpi_yoy', 'ppi_yoy', 'pmi', 'cn_money',
    'retail_sales', 'retail_sales_mom', 'industrial_yoy', 'exports_yoy',
    'stock_market_cap', 'gold_cpi_surprise', 'equity_fin_monthly', 'insider_net',
    'etf_shares', 'company', 'stock_daily', 'adj_factor',
    'finances',
)

SOURCES = _legacy_sources()
