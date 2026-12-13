"""Visual geometry regressions independent of optional model packages."""

from text_analysis.parsers.figures import discover


def sample() -> dict:
    return dict(
        width=100,
        height=100,
        page_number=1,
        blocks=[dict(type="figure", bbox=[5, 20, 95, 80], lines=[])],
        art=[
            dict(method="bitmap", digest=str(x), bbox=[x, 20, x + 40, 80])
            for x in (5, 55)
        ],
    )


def selected(p):
    discover([p])
    return [c for c in p["visual_candidates"] if not c["rejected"]]


def test_split_panels_or_keep_shared_legend():
    page = sample()
    assert len(selected(page)) == 2
    page["blocks"][0]["lines"] = [dict(text="legend", bbox=[46, 30, 54, 60])]
    assert [c["method"] for c in selected(page)] == ["layout"]


def test_table_and_heading_win_over_artwork():
    page = sample()
    page["blocks"] = [
        dict(type="table", bbox=[5, 20, 45, 80]),
        dict(type="heading", bbox=[56, 21, 94, 79]),
    ]
    assert not selected(page)


def test_label_barrier_and_panel_order():
    from text_analysis.parsers.figures import integrate

    p = sample()
    p["blocks"] += [
        dict(type="heading", text="section", bbox=[5, 81, 95, 82]),
        dict(type="caption", text="Source: x", bbox=[5, 83, 41, 84]),
    ]
    integrate([p])
    assert [b["order"] for b in p["blocks"]] == [1, 2, 3, 4]
    assert all(not b["labels"] for b in p["blocks"][:2])
    assert p["blocks"][0]["bbox"][0] < p["blocks"][1]["bbox"][0]


def test_conflicting_grid_is_review_only_and_prose_is_suppressed():
    from text_analysis.parsers.figures import integrate

    p = sample()
    p["table_candidates"] = [
        dict(method="ruled", reason="figure overlap", bbox=[5, 20, 45, 80])
    ]
    integrate([p])
    assert p["blocks"][0]["purpose"] == "table_review"
    p = sample()
    p["blocks"] = [
        dict(type="paragraph", text="long prose", bbox=[5, i, 45, i + 5])
        for i in range(20, 70, 8)
    ]
    assert len(selected(p)) == 1
