
from unittest import TestCase

from text_analysis.analysis.evaluate import LIMITS, number_risks, validate
from text_analysis.analysis.numbers import candidates, mentions


def test_financial_spans_and_context_not_selectable():
    source = "2027E 第3章 /01 股票代码：000001.SZ，变动+3.2pct、-25bp、20%-30%、−8%至−5%、1,350.5 亿元、5.73亿、超四成"
    refs = {"T001": dict(text=source, page=2, order=3, review=False)}
    nums = list(candidates(refs).values())
    assert [v["raw"] for v in nums] == [
        "+3.2pct", "-25bp", "20%-30%", "−8%至−5%", "1,350.5 亿元", "5.73亿", "超四成"
    ]
    assert [v["unit"] for v in nums] == ["百分点","bp","%","%","亿元","亿","成"]
    assert nums[2]["lower"] == "20" and nums[2]["upper"] == "30"
    assert nums[3]["normalized"] == ["-8", "-5"]
    assert nums[4]["normalized"] == "1350.5"
    assert nums[-1]["review"]
    for n in nums:
        assert n["text_ref"] == "T001" and n["page"] == 2 and n["order"] == 3
        assert source[n["start"]:n["end"]] == n["raw"]


def test_ranges_and_units_not_interchangeable_and_unsure_stays_unsure():
    evidence = [dict(text="预测 2028E 下滑 -8% 至 -5%，环比增加 3.2pct")]
    assert not number_risks("2028E 改变 −8%–−5%，提升3.2个百分点", evidence)["review"]
    assert number_risks("同比 -5%", evidence)["review"]
    assert number_risks("增长3.2%", evidence)["review"]
    assert number_risks("增长3.2亿元", evidence)["review"]
    assert mentions("区间1亿元至2000万元")[0]["risk"] == "mixed_units"
    assert mentions("系数0.44")[0]["unit"] is None


def _summary(numbers):
    return dict(
        category="其他", conclusion="解读", summary="材料不足", summary_evidence=["T001"],
        industries=[], topics=[], companies=[], keywords=[], claims=[], risks=[], figures=[],
        numbers=numbers, quality={axis:dict(score=None,reason="",evidence=[]) for axis in (
            "信息密度","数据与证据","分析深度","观点明确性","风险与客观性"
        )},
    )


def test_only_supplied_numeric_id_and_same_limits():
    text = {"T001": dict(text="收入20%–30%，另有每股值0.44", page=1, order=1)}
    refs = {**text, **candidates(text)}
    out = validate(_summary([{"ref":"N001"},{"ref":"N002"}]), refs)
    assert out["numbers"][0]["normalized"] == ["20","30"]
    assert out["numbers"][1]["unit"] is None
    assert not out["numbers"][1]["risk"]["numeric_evidence"]
    for bad in [{"ref":"N999"},{"ref":"T001","literal":"20%"},{"ref":"N001","unit":"元"}]:
        with TestCase().assertRaises(ValueError):
            validate(_summary([bad]), refs)
    with TestCase().assertRaises(ValueError):
        validate(_summary([{"ref":"N001"}] * (LIMITS["numbers"] + 1)), refs)


def test_pdf_whitespace_years_and_listed_values_keep_identity():
    refs = [{"text": "2025 年末报告比较2024 年；增速 2%/4%，规模1.2 万亿元。"}]
    assert not number_risks("2025年与2024年比较，增速2%及4%，规模1.2万亿元。", refs)["review"]
    assert number_risks("2026年增速4%", refs)["review"]
    assert mentions("规模1.2 万亿元")[0]["unit"] == "万亿元"
