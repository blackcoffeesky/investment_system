from dataclasses import replace
from unittest.mock import patch

from datahub.sources.reports import eastmoney
from datahub.sources.reports.originals import source_fields
from datahub.sources.reports.policy import decide, load_policy
from ontology import load_ontology


def _record(**fields):
    return {"infoCode": "AP202612151000000001", "title": "半导体行业专题",
            "publishDate": "2026-12-15 00:00:00.000", "reportType": 3,
            "industryCode": "1036", "industryName": "半导体", **fields}


def test_source_mapping_uses_stable_ids_and_direct_nodes():
    graph = load_ontology()
    eastmoney._validate_concept_targets(graph)
    result = eastmoney.map_candidate(_record(industryCode="", industryName="半导体设备"), 1)
    origin = result.origin
    assert origin.report_type == "industry"
    assert origin.concept_ids == ("semiconductor_equipment",)
    assert len(graph.parents(origin.concept_ids[0])) == 2
    assert source_fields(origin)["concept_ids"] == ["semiconductor_equipment"]
    assert origin.ontology_version == graph.version
    other_source = replace(origin, source="source-b", info_code="xyz",
                           concept_ids=("semiconductor_equipment", "semiconductor_equipment"))
    assert source_fields(other_source)["concept_ids"] == ["semiconductor_equipment"]

    class Renamed:
        version = graph.version

        def get(self, node_id):
            return replace(graph.get(node_id), name="显示名调整")

    with patch.object(eastmoney, "_concept_graph", return_value=Renamed()):
        assert eastmoney.map_candidate(_record(), 1).origin.concept_ids == ("semiconductors",)


def test_metadata_uncertainty_does_not_change_policy():
    policy = load_policy()
    mismatch = eastmoney.map_candidate(_record(industryName="半导体设备"), 1)
    assert mismatch.industry == "semiconductors"
    assert decide(mismatch, policy).action == "download"
    assert not mismatch.origin.concept_ids and mismatch.concept_issue
    unknown = eastmoney.map_candidate(_record(industryCode="", industryName="陌生行业"), 1)
    assert not unknown.origin.concept_ids and decide(unknown, policy).action == "review"
    assert unknown.concept_issue
    with patch.dict(eastmoney._CONCEPT_LABELS, {"made_up_concept": ("测试",)}):
        try:
            eastmoney._validate_concept_targets(load_ontology())
        except ValueError as exc:
            assert "made_up_concept" in str(exc)
        else:
            raise AssertionError("must reject invalid target configuration")


def test_coarse_type_and_authors_are_separate_from_topics():
    market = eastmoney.map_candidate(_record(reportType=4, author=["101.甲", "102.乙", "101.甲"]), 2).origin
    assert market.report_type == "market" and market.authors == ("乙", "甲")
    assert not market.concept_ids and not market.ontology_version
    stock = eastmoney.map_candidate(_record(reportType=2, researcher="甲、乙", stockCode="000001",
                                             stockName="证券"), 0).origin
    assert stock.report_type == "stock" and stock.stock_code == "000001" and not stock.concept_ids
    assert stock.authors == market.authors and stock.stock_name == "证券"
    assert eastmoney.map_candidate(_record(reportType=4), 1).origin.report_type is None
    assert eastmoney.map_candidate(_record(industryCode="1033", industryName="电池", title="固态储能"), 1).origin.concept_ids == ()
