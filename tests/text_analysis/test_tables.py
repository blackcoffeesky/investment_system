"""Pure grid regressions with no production or optional model dependencies."""

from text_analysis.parsers.tables import link_pages, recover


def make(rows):
    boxes = [
        [[j * 20, i * 10, (j + 1) * 20, (i + 1) * 10] for j in range(len(row))]
        for i, row in enumerate(rows)
    ]
    return {
        "method": "ruled",
        "rows": rows,
        "boxes": boxes,
        "bbox": [0, 0, len(rows[0]) * 20, len(rows) * 10],
    }


def run(grids, lines=None):
    p = {
        "width": 200,
        "height": 200,
        "regions": [],
        "lines": lines or [],
        "grids": grids,
        "timings": {},
    }
    recover(p)
    return p


def test_merged_headers_and_duplicate():
    grid = make([["Code", "EPS", None], [None, "2025", "2026E"], ["001", "1", "2"]])
    grid["boxes"][0][0][3] = 20
    grid["boxes"][0][1][2] = 60
    grid["boxes"][0][2] = grid["boxes"][1][0] = None
    p = run([grid, grid])
    t = p["regions"][0]["grid"]
    assert t["headers"] == [["Code"], ["EPS", "2025"], ["EPS", "2026E"]]
    assert t["cells"][0]["rowspan"] == 2 and t["cells"][1]["colspan"] == 2
    assert p["table_candidates"][1]["reason"] == "duplicate"


def test_parallel_years():
    p = run(
        [
            make(
                [
                    ["指标", "2024", "2025E", "增长", "2024", "2025E"],
                    ["利润", "1", "2", "利润", "2%", "3%"],
                    ["成本", "3", "4", "成本", "1%", "2%"],
                ]
            )
        ]
    )
    left, right = [r["grid"] for r in p["regions"]]
    assert left["bbox"][2] == right["bbox"][0]
    assert left["cells"][-1]["text"] == "4" and right["cells"][-1]["text"] == "2%"


def test_borderless_and_continuation():
    lines = [
        {
            "text": s,
            "method": "native",
            "size": 6,
            "bbox": [j * 24, i * 12, j * 24 + 20, i * 12 + 8],
        }
        for i, row in enumerate(
            [["Code", "EPS", "PE"], ["001", "2", "4"], ["002", "3", "6"]]
        )
        for j, s in enumerate(row)
    ]
    t = run([], lines)["regions"][0]["grid"]
    assert t["grid_method"] == "aligned" and t["status"] == "review"
    prev = {**t, "order": 3, "bbox": [0, 60, 68, 90]}
    link_pages(
        [
            {"blocks": [prev], "height": 100, "page_number": 1},
            {"blocks": [t], "height": 100},
        ]
    )
    assert t["possible_previous"] == [1, 3]
    for line in lines:
        line["text"] = "plain paragraph"
    assert not run([], lines)["regions"]
