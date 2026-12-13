"""Find visual regions in display points without rendering or writing files."""

import re
from collections import Counter
from .pdf import area, overlap


def _inside(a, b):
    return overlap(a, b) / area(a)


def _union(boxes):
    return [f(x) for f, x in zip((min, min, max, max), zip(*boxes))]


def _bands(parent, children, axis):
    """Require separated bands with a consistent span across the other axis."""
    cross = 1 - axis
    tolerance = 0.06 * (parent[cross + 2] - parent[cross])
    bands = []
    for box in sorted(children, key=lambda box: box[axis]):
        if bands and box[axis] < bands[-1][0][axis + 2]:
            bands[-1].append(box)
        else:
            bands.append([box])
    if len(bands) < 2:
        return False
    bounds = [_union(band) for band in bands]
    return (
        all(
            abs(box[cross] - bounds[0][cross]) <= tolerance
            and abs(box[cross + 2] - bounds[0][cross + 2]) <= tolerance
            for box in bounds
        )
        and all(left[axis + 2] < right[axis] for left, right in zip(bounds, bounds[1:]))
        and all(
            max(box[axis] for box in band) < min(box[axis + 2] for box in band)
            for band in bands
        )
    )


def _split(parent, children):
    # Require a packed set of distinct panels, not arbitrary fragments of one plot.
    if len(children) < 2 or sum(area(b) for b in children) < 0.55 * area(parent):
        return False
    if any(_inside(b, c) > 0.04 for b in children for c in children if b is not c):
        return False
    return any(_bands(parent, children, axis) for axis in (0, 1)) or all(
        any(
            (
                abs(b[0] - c[0]) + abs(b[2] - c[2]) < 0.06 * (parent[2] - parent[0])
                or abs(b[1] - c[1]) + abs(b[3] - c[3]) < 0.06 * (parent[3] - parent[1])
            )
            for c in children
            if c is not b
        )
        for b in children
    )


def discover(pages):
    counts = Counter(
        key
        for p in pages
        for key in {x["digest"] for x in p.get("art", []) if "digest" in x}
    )
    for p in pages:
        if "width" in p:
            p["visual_candidates"] = _page(p, counts)


def _page(p, counts):
    w, h = p["width"], p["height"]
    blocks = p["blocks"]
    tables = [b["bbox"] for b in blocks if b["type"] == "table"]
    labels = [
        b for b in blocks if b["type"] in ("heading", "paragraph", "caption", "list")
    ]
    candidates = []
    codes = []
    for item in p.get("art", []):
        if item["method"] != "bitmap":
            continue
        x, y, r, b = item["bbox"]
        if 0.85 * (r - x) <= b - y <= 1.15 * (r - x) and any(
            re.search("扫码|二维码|小程序|公众号", label.get("text", ""))
            and 0 <= label["bbox"][1] - b < 0.05 * h
            and x <= label["bbox"][0] <= r
            for label in labels
        ):
            codes.append(item["bbox"])

    def consider(box, method, reason=""):
        x, y, r, b = box
        box = [max(0, x), max(0, y), min(w, r), min(h, b)]
        if min(box[2] - box[0], box[3] - box[1]) < 4:
            return
        if any(_inside(box, t) > 0.55 or _inside(t, box) > 0.85 for t in tables):
            reason = "table overlap"
        if any(
            l["type"] in ("heading", "paragraph")
            and _inside(l["bbox"], box) > 0.7
            and area(l["bbox"]) > 0.32 * area(box)
            for l in labels
        ):
            reason = "text region"
        prose = [
            b
            for b in blocks
            if b["type"] in ("heading", "paragraph", "sidebar", "list")
            and _inside(b["bbox"], box) > 0.75
            and len(b.get("text", "").strip()) > 8
        ]
        if len(prose) >= 5 and sum(area(b["bbox"]) for b in prose) > 0.12 * area(box):
            reason = "dense text"
        if any(_inside(q, box) > 0.8 and area(q) > 0.18 * area(box) for q in codes):
            reason = "scan code"
        if min((r - x) / w, (b - y) / h) < 0.015 and max(r - x, b - y) > 12 * min(
            r - x, b - y
        ):
            reason = "narrow decoration"
        candidates.append(dict(bbox=box, method=method, rejected=reason))

    for b in blocks:
        if b["type"] == "figure":
            consider(b["bbox"], "layout")
    for item in p.get("art", []):
        box = item["bbox"]
        x, y, r, b = box
        edge = b < h * 0.17 or y > h * 0.76
        small = area(box) < 0.018 * w * h
        reason = ""
        if area(box) > 0.88 * w * h or min((b - y) / h, (r - x) / w) < 0.032:
            reason = "background or rule"
        elif edge and (small or counts[item.get("digest")] >= 3 or r - x > w * 0.86):
            reason = "margin decoration"
        elif small and counts[item.get("digest")] >= 3:
            reason = "repeated icon"
        elif small and not any(
            abs(l["bbox"][1] - b) < h * 0.055
            and l["type"] == "caption"
            and x < l["bbox"][2]
            and r > l["bbox"][0]
            for l in labels
        ):
            reason = "isolated icon"
        consider(box, item["method"], reason)
    keep = []
    panels = []
    for a in sorted(candidates, key=lambda t: -area(t["bbox"])):
        if a["rejected"]:
            continue
        box = a["bbox"]
        if any(_inside(box, b["bbox"]) > 0.72 for b in keep):
            a["rejected"] = "duplicate"
            continue
        if sum(_inside(panel, box) > 0.85 for panel in panels) >= 2:
            a["rejected"] = "panel group"
            continue
        children = [
            c
            for c in candidates
            if not c["rejected"]
            and c["method"] != "vector"
            and 0.10 < area(c["bbox"]) / area(box) < 0.79
            and _inside(c["bbox"], box) > 0.93
        ]
        for method in ("layout", "bitmap"):
            parts = [c["bbox"] for c in children if c["method"] == method]
            if _split(box, parts) and not any(
                l.get("text", "").strip()
                and not any(_inside(l["bbox"], s) > 0.55 for s in parts)
                for block in blocks
                if block["type"] == "figure" and block["bbox"] == box
                for l in block.get("lines", [])
            ):
                a["rejected"] = "panel group"
                panels.extend(parts)
                break
        else:
            keep.append(a)
    return candidates


def _label(block):
    text = block.get("text", "").strip()
    if re.match(r"^(?:资料|数据)?来源|^Source\b", text, re.I):
        return "source"
    if re.match(r"^(?:图(?:表)?\s*[A-Z]*\d|Fig(?:ure)?\.?\s*\d)", text, re.I):
        return "title"
    if re.match(r"^(注|单位|说明)\s*[:：]", text):
        return "note"
    if block["type"] == "caption" and not text.startswith("表"):
        return "caption"
    return ""


def _match_labels(page, visuals):
    """Resolve nearest compatible media; never jump over another content region."""
    height = page["height"]
    barriers = [
        b for b in page["blocks"] if b["type"] in ("table", "heading", "paragraph")
    ]
    for label in page["blocks"]:
        if label["type"] in ("table", "figure", "footer", "header"):
            continue
        kind = _label(label)
        if not kind:
            continue
        l, y, r, b = label["bbox"]
        hits = []
        for fig in visuals:
            x, t, u, v = fig["bbox"]
            left, right = max(l, x), min(r, u)
            gap = max(t - b, y - v, 0)
            if gap > height * 0.07 or right - left < 0.32 * min(r - l, u - x):
                continue
            lo, hi = (b, t) if b < t else (v, y)
            if any(
                o is not fig
                and o is not label
                and min(o["bbox"][2], right) > max(o["bbox"][0], left)
                and lo < (o["bbox"][1] + o["bbox"][3]) / 2 < hi
                for o in barriers + visuals
            ):
                continue
            if kind == "source" and b <= t:
                continue
            hits.append((gap, fig))
        hits.sort(key=lambda h: h[0])
        near = [fig for gap, fig in hits if gap <= hits[0][0] + 2]
        for fig in near:
            if len(near) > 1:
                fig["status"] = "review"
                fig.setdefault("label_candidates", []).append(label["order"])
            else:
                fig["labels"].setdefault(kind, []).append(label["order"])
                if (
                    kind in ("note", "caption")
                    and gap_to_box(label["bbox"], fig["bbox"]) < height * 0.02
                ):
                    fig["crop_bbox"] = _union([fig["crop_bbox"], label["bbox"]])
    # Join adjacent fragments from the same caption region by reference.
    by_order = {b["order"]: b for b in page["blocks"]}
    for fig in visuals:
        labels = fig["labels"]
        titles = labels.get("title", [])
        for order in list(labels.get("caption", [])):
            fragment = by_order[order]
            for title in (by_order[i] for i in titles[:]):
                if not set(title.get("regions", ())).intersection(
                    fragment.get("regions", ())
                ):
                    continue
                x, y, r, b = title["bbox"]
                l, u, _, v = fragment["bbox"]
                line_height = max(b - y, v - u)
                if (
                    abs(y - u) <= 0.4 * line_height
                    and -line_height <= l - r <= line_height
                    or abs(x - l) <= line_height
                    and 0 <= u - b <= line_height
                ):
                    titles.append(order)
                    labels["caption"].remove(order)
                    break
    # A single centered source and heading spanning a panel group describe the group.
    for c in page["visual_candidates"]:
        if c["rejected"] != "panel group":
            continue
        group = [f for f in visuals if _inside(f["bbox"], c["bbox"]) > 0.92]
        if not group or any(
            f["labels"].get("source") or f["labels"].get("title") for f in group
        ):
            continue
        x, t, u, v = c["bbox"]
        for k in ("source", "heading"):
            options = [
                b
                for b in page["blocks"]
                if (
                    k == "source"
                    and _label(b) == "source"
                    and 0 <= b["bbox"][1] - v < height * 0.045
                    or k == "heading"
                    and b["type"] == "heading"
                    and 0 <= t - b["bbox"][3] < height * 0.06
                )
                and abs(sum(b["bbox"][::2]) - x - u) < 0.2 * (u - x)
            ]
            if len(options) == 1:
                for f in group:
                    f.setdefault("group_labels", {})[k] = [options[0]["order"]]


def gap_to_box(a, b):
    return max(0, a[1] - b[3], b[1] - a[3])


def assemble(page):
    """Insert figures without reordering existing prose or changing table content."""
    blocks = page["blocks"]
    original = [b for b in blocks if b["type"] == "figure"]
    text = [b for b in blocks if b["type"] != "figure"]
    visuals = []
    for c in page["visual_candidates"]:
        if c["rejected"]:
            continue
        box = c["bbox"]
        source = next((o for o in original if o["bbox"] == box), None)
        fig: dict = dict(
            source or {},
            type="figure",
            figure_type="figure",
            bbox=box,
            method=c["method"],
            page_number=page["page_number"],
            crop_bbox=box,
            labels={},
            status="ok" if source and source.get("status") != "review" else "review",
        )
        if not source:
            fig["lines"] = [
                line
                for o in original
                for line in o.get("lines", [])
                if _inside(line["bbox"], box) > 0.6
            ]
            fig["text"] = "\n".join(l["text"] for l in fig["lines"])
        if any(
            t["method"] == "ruled"
            and t.get("reason") == "figure overlap"
            and min(_inside(box, t["bbox"]), _inside(t["bbox"], box)) > 0.70
            for t in page.get("table_candidates", [])
        ):
            fig.update(
                purpose="table_review",
                status="review",
                reasons=["grid and figure overlap"],
            )
        visuals.append(fig)
    page["figure_regions"] = original
    for fig in sorted(visuals, key=lambda f: (f["bbox"][1], f["bbox"][0])):
        x, y, r, b = fig["bbox"]
        pos = next(
            (
                i
                for i, o in enumerate(text)
                if o["type"] in ("sidebar", "footer", "header")
                or (
                    o["bbox"][1] > (y + b) / 2
                    and min(r, o["bbox"][2]) > max(x, o["bbox"][0])
                )
            ),
            len(text),
        )
        text.insert(pos, fig)
    page["blocks"] = text
    for i, b in enumerate(text, 1):
        b["order"] = i
    _match_labels(page, visuals)
    for f in visuals:
        x, y, r, b = f["crop_bbox"]
        for item in page.get("art", []):
            box = item["bbox"]
            if (
                item["method"] == "vector"
                and _inside(box, f["bbox"]) > 0.9
                and area(box) > 0.65 * area(f["bbox"])
            ):
                x, y, r, b = _union([[x, y, r, b], box])
        # A detached source line can slightly overlap the detector margin.
        for order in f["labels"].get("source", []):
            top = text[order - 1]["bbox"][1]
            if b - page["height"] * 0.012 < top <= b + 1:
                b = top - 2
        f["crop_bbox"] = [
            max(0, round(x - 1, 1)),
            max(0, round(y - 1, 1)),
            min(page["width"], round(r + 1, 1)),
            min(page["height"], round(b + 1, 1)),
        ]
    for t in text:
        if t["type"] == "table" and t["status"] == "failed":
            t["review_image"] = dict(
                bbox=t["bbox"],
                crop_bbox=t["bbox"],
                purpose="table_review",
                status="review",
            )


def integrate(pages):
    # Table linkage uses the old order. Rebase references after inserting panels.
    for page in pages:
        # Dense prose can be swallowed by a layout figure. Preserve every line.
        blocks = []
        for block in page["blocks"]:
            lines = block.get("lines", [])
            if (
                block["type"] == "figure"
                and sum(
                    len(l["text"]) >= 24 and bool(re.search("[。，；]", l["text"]))
                    for l in lines
                )
                >= 4
            ):
                page.setdefault("text_regions", []).append(block)
                blocks.extend(
                    dict(line, type="paragraph", status="review") for line in lines
                )
            else:
                blocks.append(block)
        page["blocks"] = blocks
    discover(pages)
    refs = {}
    for page in pages:
        if "width" not in page:
            continue
        for b in page["blocks"]:
            if b["type"] == "table":
                refs[page["page_number"], b["order"]] = b
        assemble(page)
    for table in refs.values():
        for name in ("continuation_candidates", "possible_previous"):
            if name not in table:
                continue

            def rebase(ref):
                return [ref[0], refs[tuple(ref)]["order"]]

            table[name] = (
                [rebase(ref) for ref in table[name]]
                if name == "continuation_candidates"
                else rebase(table[name])
            )
