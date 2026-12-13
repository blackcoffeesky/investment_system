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


def test_content_reuse_and_reference_validation():
    from hashlib import sha256
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from text_analysis.images import _publish, _key, resolve_image

    with TemporaryDirectory() as work:
        root = Path(work)
        data = b"same bytes"
        digest = sha256(data).hexdigest()
        identity = ("a" * 64, "layout", "4-dev")
        box = [10, 20, 50, 90]
        records = []
        for n in (1, 2):
            key = _key(identity, n, box, "v1")
            assert key == _key(identity, n, [10.001, 20, 50, 90], "v1")
            record = dict(
                sha256=identity[0],
                parser_id=identity[1],
                parser_version=identity[2],
                page_number=n,
                crop_bbox=box,
                extraction_version="v1",
                image_sha256=digest,
                evidence_id=key,
                image_path=f"images/{digest}.png",
            )
            records.append(_publish(root, record, data))
        assert len(list(root.rglob("*.png"))) == 1
        doc = dict(
            sha256=identity[0],
            parser_id=identity[1],
            parser_version=identity[2],
            images=records,
        )
        key = records[0]["evidence_id"]
        assert records[1]["evidence_id"] != key
        assert resolve_image(doc, root, key) == records[0]
        for other, ref in [
            ({**doc, "sha256": "b" * 64}, key),
            ({**doc, "parser_version": "x"}, key),
            (doc, "unknown"),
        ]:
            try:
                resolve_image(other, root, ref)
            except ValueError:
                continue
            raise AssertionError("invalid reference")
        path = root / records[0]["image_path"]
        path.write_bytes(b"corrupt")
        try:
            resolve_image(doc, root, key)
        except ValueError:
            pass
        else:
            raise AssertionError("bad image hash")
        path.unlink()
        try:
            resolve_image(doc, root, key)
        except FileNotFoundError:
            pass
        else:
            raise AssertionError("missing image")


def test_markdown_preserves_columns_when_header_is_short():
    from text_analysis.images import markdown

    table = dict(
        type="table",
        status="review",
        headers=[["A"]],
        header_state="suspect",
        header_rows=1,
        cells=[dict(row=1, column=2, text="-1.2%")],
    )
    content = " ".join(markdown(dict(pages=[dict(page_number=1, blocks=[table])])))
    assert (
        "列数不一致" in content
        and "|列1|列2|列3|" in content
        and "|||-1.2%|" in content
    )


def test_scan_label_and_dense_report_prose():
    from text_analysis.parsers.figures import integrate

    page = sample()
    page["art"] = [dict(method="bitmap", digest="a", bbox=[30, 25, 70, 65])]
    page["blocks"].append(dict(type="caption", bbox=[35, 66, 60, 72], text="公众号"))
    assert not selected(page)
    page = sample()
    page["art"] = []
    page["blocks"][0]["lines"] = [
        dict(
            text="本季度的经营情况，详见上市公司披露的年度报告和财务分析。",
            bbox=[5, y, 92, y + 5],
        )
        for y in range(21, 65, 10)
    ]
    integrate([page])
    assert [b["type"] for b in page["blocks"]] == ["paragraph"] * 5
