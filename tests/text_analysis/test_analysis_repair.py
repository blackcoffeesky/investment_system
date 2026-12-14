
from text_analysis.analysis.contract import BudgetError
from text_analysis.analysis.evaluate import analyze, WEIGHTS


def canned():
    return dict(
        category="行业研究", conclusion="管理层初步预计增长", summary="仅为预测。",
        summary_evidence=["T001"], industries=[], topics=[], companies=[], keywords=[],
        claims=[dict(text="初步预计增长", explanation="研报引用预测", qualification="尚未实现",
                     kind="预测", evidence=["T001"])],
        risks=[], figures=[], numbers=[{"ref":"N001"}],
        quality={k:dict(score=None, reason="材料不足", evidence=[]) for k in WEIGHTS},
    )


REFS = {"T001": dict(text="管理层初步预计收入增长20%-30%。", page=1, order=2, review=False)}


def test_field_repair_keeps_other_items_and_original_response():
    data = canned()
    data["numbers"][0] = {"ref":"N999"}
    events = []
    def call(stage, material, refs, images, prompt, ceiling):
        assert "T001" in refs and "N001" in refs
        if stage == "summary":
            return data
        assert stage == "summary-repair" and '"numbers", 0' in prompt and "N999" in prompt
        return {"replacement":{"ref":"N001"}}
    result = analyze(call, {}, REFS, {}, events=events)
    assert result["numbers"][0]["value"] == "20%-30%"
    assert not result["reader_review"]
    assert data["numbers"][0]["ref"] == "N999"
    assert events[0]["stage"] == "summary" and events[0]["path"] == ["numbers",0]


def test_salvage_is_not_strict_and_visual_reference_cannot_be_faked():
    data = canned()
    data["figures"] = [dict(text="图", explanation="", qualification="", kind="图",
                            evidence=["T001"])]
    events = []
    def call(stage, material, refs, images, prompt, ceiling):
        return data if stage == "summary" else {"replacement":["F001"]}
    result = analyze(call, {}, REFS, {}, events=events)
    assert result["reader_review"] and not result["figures"]
    assert any(x["failure"] == "salvaged" for x in events)


def test_budget_failure_not_sent_for_model_repair():
    seen, events = [], []
    def call(stage, material, refs, images, prompt, ceiling):
        seen.append(stage)
        raise BudgetError("cap")
    try:
        analyze(call, {}, REFS, {}, events=events)
    except BudgetError:
        pass
    else:
        raise AssertionError("budget failure was not propagated")
    assert seen == ["summary"] and events[0]["failure"] == "budget"
