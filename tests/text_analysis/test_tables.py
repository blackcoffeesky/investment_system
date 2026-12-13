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


def test_lossless_financial_strings():
    from text_analysis.parsers.tables import inspect_cell

    for text, kind in [
        ("002436.SZ", "code"),
        ("-12.50%", "number"),
        ("(3.25)", "number"),
        ("1,250.80", "number"),
        ("2026E", "year"),
        ("—", "missing"),
        ("N/A", "missing"),
        ("", "missing"),
    ]:
        cell = {
            "text": text,
            "method": "native",
            "status": "ok",
            "bbox": [0, 0, 30, 10],
        }
        inspect_cell(cell, "", [])
        assert cell["kind"] == kind and cell["text"] == text


def test_ocr_sign_conflict_and_missing():
    from text_analysis.parsers.tables import inspect_cell

    alt = {"text": "100%", "confidence": 0.98, "bbox": [1, 1, 29, 9], "method": "ocr"}
    for text in ("-100%", ""):
        c = {"text": text, "method": "native", "status": "ok", "bbox": [0, 0, 30, 10]}
        inspect_cell(c, "YoY", [alt])
        assert (
            c["status"] == "review"
            and c["text"] == text
            and c["alternatives"][0]["text"] == "100%"
        )


def test_frame_figure_and_directory_rejection():
    frame = make([["header", "body"], ["page", "1"]])
    frame["bbox"] = [0, 0, 200, 200]
    assert run([frame])["table_candidates"][0]["reason"] == "page frame"
    grid = make([["item", "value"], ["a", "1"]])
    p = {
        "width": 200,
        "height": 200,
        "lines": [],
        "regions": [{"type": "figure", "bbox": grid["bbox"]}],
        "grids": [grid],
        "timings": {},
    }
    recover(p)
    assert p["table_candidates"][0]["reason"] == "figure overlap"
    assert (
        run([make([["a.....", "3"], ["b.....", "4"]])])["table_candidates"][0]["reason"]
        == "directory"
    )


def test_incomplete_header_and_headless_continuation():
    p = run([make([["Item", "2025A", "2025A"], ["X", "3", "4"]])])
    assert "duplicate header paths" in p["regions"][0]["grid"]["reasons"]
    a = run([make([["Name", "EPS", "PE"], ["A", "1", "2"]])])["regions"][0]["grid"]
    b = run([make([["B", "3", "4"], ["C", "5", "6"]])])["regions"][0]["grid"]
    a.update(order=1)
    link_pages(
        [
            {"blocks": [a], "height": 25, "width": 100, "page_number": 1},
            {"blocks": [b], "width": 100, "height": 100},
        ]
    )
    assert b["header_rows"] == 0 and b["candidate_headers"] == a["headers"]
    assert b["status"] == "review" and b["cells"][0]["text"] == "B"


def test_previous_table_is_not_overwritten():
    from copy import deepcopy

    a = run([make([["Name", "EPS", "PE"], ["A", "1", "2"]])])["regions"][0]["grid"]
    a["order"] = 1
    b = deepcopy(a)
    b["order"] = 2
    b["bbox"] = [100, 0, 160, 20]
    for c in b["cells"]:
        c["bbox"][0] += 100
        c["bbox"][2] += 100
    cur = run([make([["B", "3", "4"], ["C", "5", "6"]])])["regions"][0]["grid"]
    pages = [
        {"blocks": [a, b], "height": 25, "width": 200, "page_number": 1},
        {"blocks": [cur], "width": 200, "height": 100},
    ]
    link_pages(pages)
    assert cur["possible_previous"] == [1, 1], cur["possible_previous"]
    saved = deepcopy(cur)
    link_pages(pages)
    assert saved == cur


def test_ambiguous_and_unrelated():
    from copy import deepcopy

    a = run([make([["Name", "EPS", "PE"], ["A", "1", "2"]])])["regions"][0]["grid"]
    a["order"] = 1
    b = deepcopy(a)
    b["order"] = 2
    cur = deepcopy(a)
    pages = [
        {"blocks": [a, b], "height": 25, "width": 200, "page_number": 1},
        {"blocks": [cur], "width": 200, "height": 100},
    ]
    link_pages(pages)
    assert "possible_previous" not in cur and len(cur["continuation_candidates"]) == 2
    other = deepcopy(a)
    other["bbox"][2] += 50
    pages[1]["blocks"] = [other]
    link_pages(pages)
    assert "possible_previous" not in other
    pages = [
        {"blocks": [deepcopy(a)], "height": 25, "width": 200, "page_number": i}
        for i in [1, 2, 3]
    ]
    link_pages(pages)
    assert pages[2]["blocks"][0]["possible_previous"] == [2, 1]


def test_different_numbered_tables_and_missing_header():
    from copy import deepcopy
    from text_analysis.parsers.tables import display_headers

    a = run([make([["Name", "EPS", "PE"], ["A", "1", "2"]])])["regions"][0]["grid"]
    a.update(title="Table 1", order=1)
    b = deepcopy(a)
    b["title"] = "Table 2"
    pages = [
        {"blocks": [t], "height": 25, "width": 200, "page_number": i}
        for i, t in enumerate([a, b], 1)
    ]
    link_pages(pages)
    assert "possible_previous" not in b
    cur = run([make([["B", "3", "4"], ["C", "5", "6"]])])["regions"][0]["grid"]
    pages[1]["blocks"] = [cur]
    link_pages(pages)
    assert cur["header_rows"] == 0 and cur["cells"][0]["text"] == "B"
    assert cur["candidate_headers"] == a["headers"] and display_headers(cur) == [
        "列1",
        "列2",
        "列3",
    ]
