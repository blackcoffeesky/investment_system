"""Find visual regions in display points without rendering or writing files."""

from collections import Counter
from .pdf import area, overlap


def _inside(a, b):
    return overlap(a, b) / area(a)


def _union(boxes):
    return [f(x) for f, x in zip((min, min, max, max), zip(*boxes))]


def _split(parent, children):
    # Require a packed set of distinct panels, not arbitrary fragments of one plot.
    if len(children) < 2 or sum(area(b) for b in children) < 0.55 * area(parent):
        return False
    if any(_inside(b, c) > 0.04 for b in children for c in children if b is not c):
        return False
    return all(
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
    for a in sorted(candidates, key=lambda t: -area(t["bbox"])):
        if a["rejected"]:
            continue
        box = a["bbox"]
        if any(_inside(box, b["bbox"]) > 0.72 for b in keep):
            a["rejected"] = "duplicate"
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
                break
        else:
            keep.append(a)
    return candidates
