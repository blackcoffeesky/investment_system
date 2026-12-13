"""Visual geometry regressions independent of optional model packages."""

from text_analysis.parsers.figures import discover


def sample():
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
