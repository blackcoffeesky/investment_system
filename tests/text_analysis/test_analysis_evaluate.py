from text_analysis.analysis.contract import citations
from text_analysis.analysis.reading import number_risks


def test_request_reference_and_sign_and_unit_checks():
    permitted = {"T001": {"text": "管理层初步预计 2027E 降至 -12.5%", "review": False}}
    for wrong in ("T002", "F001"):
        try:
            citations({"evidence": [wrong]}, permitted)
        except ValueError:
            pass
        else:
            raise AssertionError("out of request reference accepted")
    cited = citations({"evidence": ["T001"]}, permitted)
    assert not number_risks("2027E 或达 -12.5%", cited)["review"]
    assert number_risks("2027A 达到 12.5%", cited)["review"]
    assert number_risks("-12.5亿元", cited)["unverified_units"]
    assert number_risks("下降", [{**cited[0], "review": True}])["review"]
