
from unittest import TestCase

from tests.text_analysis.evaluation.contrast import compare


def test_modality_comparison_requires_matched_text_and_real_images():
    def row(mode):
        refs = ["T001", "N001"] + (["B001"] if mode != "A" else [])
        imgs = ["F001"] if mode == "C" else []
        return dict(config={"mode": mode}, metadata={"sample": "4"}, identity={"sha256": "shared"},
                    model="flash", status="complete", run_id="id", calls=[
                        dict(purpose="summary", refs=refs + imgs, images=imgs, seconds=1.01)
                    ])
    rows = [row(m) for m in "ABC"]
    assert compare(rows)["C"]["scope"] == {"T":1,"N":1,"B":1,"F":1}
    rows[1]["calls"][0]["refs"][0] = "T002"
    with TestCase().assertRaises(ValueError):
        compare(rows)
