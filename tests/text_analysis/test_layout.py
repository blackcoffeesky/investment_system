"""Layout regressions independent of optional PDF and inference packages."""

from text_analysis.parsers.layout import broken, organize, reading_text
from text_analysis.parsers.ocr import merge_ocr
from text_analysis.parsers.pdf import pixels, points


def line(text, x, y, width=40):
    return {
        "text": text,
        "bbox": [x, y, x + width, y + 4],
        "method": "native",
        "size": 4,
    }


def page(lines, regions=None):
    p = {
        "width": 100,
        "height": 150,
        "page_number": 1,
        "regions": regions or [],
        "lines": lines,
    }
    organize(p)
    return p


def test_columns_and_spanners():
    p = page(
        [
            line("title", 1, 0, 94),
            line("A", 2, 10),
            line("C", 55, 10),
            line("B", 2, 20),
            line("D", 55, 20),
            line("section", 1, 30, 97),
            line("E", 2, 40),
            line("G", 55, 40),
            line("F", 2, 50),
            line("H", 55, 50),
        ]
    )
    assert reading_text(p).split() == [
        "title",
        "A",
        "B",
        "C",
        "D",
        "section",
        "E",
        "F",
        "G",
        "H",
    ]


def test_sidebar_both_sides():
    for x, y in [(2, 74), (33, 2)]:
        p = page(
            [line("body", x, t, 62) for t in (10, 20, 30)]
            + [line("quote", y, t, 20) for t in (12, 22, 32)]
        )
        assert reading_text(p).split() == ["body"] * 3
        assert len([b for b in p["blocks"] if b["type"] == "sidebar"]) == 3


def test_toc_alignment_and_media():
    p = page(
        [
            line("目录", 1, 1),
            line("02", 3, 22, 5),
            line("标题二", 12, 20),
            line("01", 3, 12, 5),
            line("标题一", 12, 10),
        ]
    )
    assert reading_text(p).split() == ["目录", "01", "标题一", "02", "标题二"]
    p = page(
        [line("A", 1, 10), line("1234", 2, 20), line("B", 1, 32)],
        [{"id": 1, "type": "table", "confidence": 0.9, "bbox": [1, 19, 80, 26]}],
    )
    assert reading_text(p) == "A\nB"
    assert p["blocks"][1]["text"] == "1234"


def test_ocr_spatial_conflict_and_geometry():
    lines = [line("100", 1, 10)]
    assert merge_ocr(lines, [1, 10, 41, 14], "100", 0.98) == "duplicate"
    assert merge_ocr(lines, [1, 10, 41, 14], "-100", 0.98) == "conflict"
    assert lines[0]["text"] == "100" and lines[0]["status"] == "review"
    assert merge_ocr(lines, [1, 20, 41, 24], "100", 0.99) == "added"
    assert lines[1]["status"] == "review" and broken("字\ufffd")
    assert points(pixels([1, 2, 3, 4], 100, 200, (200, 400)), 100, 200, (200, 400)) == [
        1,
        2,
        3,
        4,
    ]


def test_bullet_inside_caption_and_ocr_header():
    p = page(
        [
            line("● 新产品", 5, 50),
            line("进度不确定。", 7, 55),
            line("表1", 5, 62),
            line("分析", 2, 2),
        ],
        [{"type": "caption", "id": 1, "bbox": [4, 49, 60, 68], "confidence": 0.8}],
    )
    assert reading_text(p).splitlines()[-2:] == ["● 新产品", "进度不确定。"]
    assert next(t for t in p["blocks"] if t["text"] == "表1")["type"] == "caption"


def test_local_missing_title_and_garbled_figure():
    from text_analysis.parsers.ocr import targets

    lines = [line("正文" * 60, 2, 20)]
    regions = [{"type": "heading", "bbox": [5, 2, 80, 15]}]
    assert targets(lines, regions, 100, 150) == [([5, 2, 80, 15], "missing")]
    p = page(
        [line("�", 1, 10)],
        [{"type": "figure", "id": 1, "bbox": [0, 8, 85, 90], "confidence": 0.99}],
    )
    assert p["blocks"][0]["status"] == "review" and not reading_text(p)


def test_review_keeps_native_projection():
    rows = [line("-100%", 3, 10)]
    assert merge_ocr(rows, [3, 10, 43, 14], "100%", 0.98) == "conflict"
    result = page(rows)
    assert reading_text(result) == "-100%"
    block = result["blocks"][0]
    assert block["status"] == "review"
    assert block["alternatives"][0]["text"] == "100%"
