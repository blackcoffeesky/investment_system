"""Display-space PDF layout with native lines and supplemental text recognition."""

from __future__ import annotations

import re
from functools import lru_cache
from hashlib import sha256
from statistics import median
from time import perf_counter

from . import figures, tables
from .pdf import area, broken, overlap, pixels, points, document_pages

LABELS = {
    "text": "paragraph",
    "title": "heading",
    "figure": "figure",
    "table": "table",
    "figure_caption": "caption",
    "table_caption": "caption",
    "header": "header",
    "footer": "footer",
    "reference": "reference",
}
MEDIA = {"figure", "table"}


def compact(s):
    return "".join(s.split()).casefold()


@lru_cache(maxsize=1)
def _layout():
    from rapid_layout import RapidLayout

    return RapidLayout(conf_thresh=0.4, engine_cfg={"intra_op_num_threads": 2})


@lru_cache(maxsize=1)
def _ocr():
    from rapidocr_onnxruntime import RapidOCR

    return RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)


def detect(image, w, h):
    import numpy as np

    p = _layout()(np.asarray(image)[:, :, ::-1].copy())
    return [
        {
            "id": i,
            "type": LABELS.get(label, "unknown"),
            "label": label,
            "confidence": float(score),
            "bbox": points(box, w, h, image.size),
        }
        for i, (box, label, score) in enumerate(
            zip(p.boxes or [], p.class_names or [], p.scores or []), 1
        )
    ]


def targets(lines, regions, w, h, grids=()):
    text = compact("".join(b["text"] for b in lines))
    if len(text) < 70 and (not any(r["type"] == "figure" for r in regions) or not text):
        return [([0, 0, w, h], "sparse")]
    boxes = []
    for r in regions:
        box = r["bbox"]
        if r["type"] not in {"paragraph", "heading", "caption", "figure", "table"}:
            continue
        content = "".join(
            b["text"] for b in lines if overlap(box, b["bbox"]) > 0.5 * area(b["bbox"])
        )
        if r["type"] == "table":
            if not content.strip() or broken(content):
                boxes.append(
                    (box, "table encoding" if content.strip() else "table missing")
                )
            continue
        if r["type"] == "figure" and area(box) > 0.05 * w * h and len(text) > 30:
            continue
        if box[2] - box[0] < 0.08 * w or box[1] > 0.92 * h:
            continue
        if not re.search(r"[A-Za-z\u4e00-\u9fff]{2}", compact(content)) and (
            r["type"] != "figure" or not content.strip()
        ):
            boxes.append((box, "missing"))
    for grid in grids:
        for row, boxes_row in zip(grid["rows"], grid["boxes"]):
            for text, cell in zip(row, boxes_row):
                if cell and broken(text or ""):
                    boxes.append((cell, "cell encoding"))
    for b in lines:
        if broken(b["text"]) and not any(
            overlap(b["bbox"], r["bbox"]) > 0.5 * area(b["bbox"])
            for r in regions
            if r["type"] in MEDIA
        ):
            boxes.append((b["bbox"], "encoding"))
    selected = []
    for box, reason in sorted(boxes, key=lambda item: -area(item[0])):
        if not any(overlap(box, b) > 0.8 * area(box) for b, _ in selected):
            selected.append((box, reason))
    return selected


def merge_ocr(lines, box, text, score):
    matches = [
        b
        for b in lines
        if overlap(box, b["bbox"]) > 0.55 * min(area(box), area(b["bbox"]))
    ]
    if any(compact(text) == compact(b["text"]) for b in matches):
        return "duplicate"
    if matches:
        best = max(matches, key=lambda b: overlap(box, b["bbox"]))
        best.setdefault("alternatives", []).append(
            {"text": text, "bbox": box, "confidence": score}
        )
        best["status"] = "review"
        return "conflict"
    lines.append(
        {
            "text": text,
            "bbox": box,
            "confidence": score,
            "method": "ocr",
            "size": box[3] - box[1],
            "status": "review" if re.search(r"\d", text) or score < 0.9 else "ok",
        }
    )
    return "added"


def supplement(image, lines, regions, w, h, grids=()):
    import numpy as np

    attempts = []
    for box, reason in targets(lines, regions, w, h, grids):
        x, y, r, b = box
        crop = pixels([x - 4, y - 4, r + 4, b + 4], w, h, image.size)
        attempt: dict = {
            "reason": reason,
            "pixels": crop,
            "added": 0,
            "duplicate": 0,
            "conflict": 0,
        }
        attempts.append(attempt)
        try:
            hits, _ = _ocr()(np.asarray(image.crop(crop))[:, :, ::-1].copy())
            for corners, text, score in hits or []:
                pts = np.array(corners) + crop[:2]
                rect = points([*pts.min(0), *pts.max(0)], w, h, image.size)
                attempt[merge_ocr(lines, rect, text, float(score))] += 1
        except Exception as exc:  # noqa: BLE001 - retain the page and record backend failures
            attempt["error"] = repr(exc)
    return attempts


def parse_layout(data: bytes):
    """Parse a single PDF in memory. No SQLite reads or writes."""
    import pymupdf as fitz

    with fitz.open(stream=data, filetype="pdf") as doc:
        return parse_document(doc, sha256(data).hexdigest())


def parse_document(doc, digest):
    pages = []
    for info, lines, image in document_pages(doc):
        errors = info.setdefault("errors", [])
        info["native_text"] = "\n".join(line["text"] for line in lines)
        regions = []
        attempts = []
        if image is not None:
            info["render_size"] = image.size
            w, h = info["width"], info["height"]
            try:
                regions = detect(image, w, h)
            except Exception as exc:  # noqa: BLE001 - retain the page and record backend failures
                errors.append("layout: " + repr(exc))
            started = perf_counter()
            attempts = supplement(image, lines, regions, w, h, info["grids"])
            info["timings"]["ocr"] = perf_counter() - started
            errors.extend(a["error"] for a in attempts if "error" in a)
        pages.append(dict(**info, regions=regions, ocr=attempts, lines=lines))
    for page in pages:
        if "width" in page:
            tables.recover(page)
            organize(page)
        else:
            page["blocks"] = []
            page["status"] = "failed"
    tables.link_pages(pages)
    figures.integrate(pages)
    return {
        "sha256": digest,
        "parser_id": "text_analysis.layout",
        "parser_version": "4.1-dev",
        "pages": pages,
    }


def _xy(item):
    x, y, _, _ = item["bbox"]
    return y, x


def _row_order(items):
    """Align nearby number/title baselines without sorting an entire page by y."""
    rows = []
    for item in sorted(items, key=_xy):
        _x, y, _r, b = item["bbox"]
        if rows and y < rows[-1][0]:
            rows[-1][1].append(item)
        else:
            rows.append((y + (b - y) * 0.65, [item]))
    return [item for _, row in rows for item in sorted(row, key=lambda z: z["bbox"][0])]


def reading_order(items, w):
    """Find persistent gutters. Spanning blocks divide independent vertical bands."""
    if len(items) < 4:
        return _row_order(items)
    # Candidate gutters sit just before repeated line starts, including asymmetric columns.
    starts = {}
    for item in items:
        left = item["bbox"][0]
        if 0.16 * w < left < 0.86 * w:
            starts.setdefault(round(left / w * 60), []).append(left)
    best = 0
    groups = None
    for xs in starts.values():
        if len(xs) < 2:
            continue
        split = min(xs) - 0.006 * w
        left, right, spans = [], [], []
        for t in items:
            x, _y, r, b = t["bbox"]
            (left if r <= split else right if x >= split else spans).append(t)
        if min(len(left), len(right)) < 2:
            continue

        def extent(col):
            return min(t["bbox"][1] for t in col), max(t["bbox"][3] for t in col)

        a, b = extent(left)
        c, d = extent(right)
        if max(a, c) >= min(b, d):
            continue
        if any(
            max(t["bbox"][2] - t["bbox"][0] for t in col) < 0.12 * w
            for col in (left, right)
        ):
            continue
        score = (
            min(len(left), len(right)) * 2
            + len(xs)
            - sum(a < t["bbox"][1] < b for t in spans) * 2
        )
        if score > best:
            best = score
            groups = (left, right, spans)
    if not groups:
        return _row_order(items)
    left, right, spans = groups
    result = []
    for divider in sorted(spans, key=_xy):
        for col in (left, right):
            result.extend(_row_order([t for t in col if _xy(t) < _xy(divider)]))
            col[:] = [t for t in col if _xy(t) >= _xy(divider)]
        result.append(divider)
    return result + _row_order(left) + _row_order(right)


def _classify(line, regions, h, normal):
    box = line["bbox"]
    s = compact(line["text"])
    matches = [
        r
        for r in regions
        if not r.get("inactive") and overlap(box, r["bbox"]) > 0.48 * area(box)
    ]
    matches.sort(
        key=lambda r: (
            not bool(r.get("grid", {}).get("cells")),
            area(r["bbox"]),
            -(r["confidence"] or 0),
        )
    )
    line["regions"] = [r["id"] for r in matches]
    kind = matches[0]["type"] if matches else "paragraph"
    if matches and matches[0].get("grid", {}).get("cells"):
        return "table"
    if kind == "header" and line["method"] == "ocr" and len(s) <= 9:
        return "header"
    large = line["size"] >= normal * 1.24 or line["size"] > 0.041 * h
    if re.search(r"@|证书编号|分析师[）)]|联系邮箱", s) and box[1] < h * 0.45:
        return "sidebar"
    if re.match(r"(图|表)[a-z]*\d+[\s：:]|^图表\s*\d+", line["text"], re.IGNORECASE):
        return "caption"
    if re.match(r"(资料来源|数据来源|来源|图表?\d+[:：]|表\d+[:：])", s):
        return "caption"
    if re.search(r"[.·…]{4,}\d+$", s):
        return "toc"
    if box[1] > 0.88 * h and re.fullmatch(r"\d+/\d+", s):
        return "footer"
    if box[1] > 0.93 * h and (
        kind == "footer"
        or re.fullmatch(r"(page)?\d+(/\d+)?", s)
        or line["size"] <= normal * 1.05
    ):
        return "footer"
    if (
        large
        and box[1] < 0.18 * h
        and len(s) > 1
        and (
            kind not in MEDIA
            or (kind == "figure" and line["size"] > 0.04 * h and not broken(s))
        )
    ):
        return "heading"
    if kind in MEDIA:
        return kind
    if kind in ("header", "footer") and 0.13 * h < box[1] < 0.89 * h:
        kind = "paragraph"
    if (
        kind == "heading"
        and not large
        and matches
        and matches[0]["bbox"][3] - matches[0]["bbox"][1] > 2.3 * (box[3] - box[1])
    ):
        kind = "paragraph"
    if kind == "paragraph":
        if re.match(r"[●⚫•▪»◆]|\d+[、.](?!\d)", s):
            return "list"
        if large and len(s) < 60:
            return "heading"
    return kind


def _sidebar(lines, w):
    # Wide repeated narrative lines define the main column even with a dense quote panel.
    wide = [
        t["bbox"]
        for t in lines
        if t["type"] in ("paragraph", "list")
        and 0.51 * w < t["bbox"][2] - t["bbox"][0] < 0.77 * w
    ]
    if len(wide) < 3:
        return
    x = median(b[0] for b in wide)
    right = median(b[2] for b in wide)
    for side in ("left", "right"):
        if (x if side == "left" else w - right) < 0.22 * w:
            continue
        col = [
            t
            for t in lines
            if (
                t["bbox"][2] <= x + 0.002 * w
                if side == "left"
                else t["bbox"][0] >= right - 0.002 * w
            )
            and t["type"] not in ("header", "footer")
        ]
        if len(col) < 3:
            continue
        for t in col:
            if t["type"] in MEDIA:
                continue
            t["role"] = "sidebar"
            t["subtype"] = t["type"]
            t["type"] = "sidebar"


def _toc(lines):
    numbers = [
        t
        for t in lines
        if re.fullmatch(r"\d{1,2}", compact(t["text"])) and t["type"] != "footer"
    ]
    if len(numbers) < 2 or not any(
        compact(t["text"]) in ("目录", "contents") for t in lines
    ):
        return False
    for num in numbers:
        _x, y, r, b = num["bbox"]
        candidates = [
            t
            for t in lines
            if t["bbox"][0] >= r
            and t["bbox"][1] < b
            and t["bbox"][3] > y
            and len(compact(t["text"])) > 2
        ]
        if candidates:
            title = min(candidates, key=lambda t: t["bbox"][0])
            num["type"] = title["type"] = "toc"
            num["entry"] = title["entry"] = compact(num["text"])
    return True


def organize(page):
    w, h = page["width"], page["height"]
    lines = page.pop("lines")
    regions = page["regions"]
    normal = median(t["size"] for t in lines) if lines else h * 0.015
    for t in lines:
        t["type"] = _classify(t, regions, h, normal)
        t.setdefault("status", "ok")
        if broken(t["text"]) or t["type"] == "unknown":
            t["status"] = "review"
    # A caption region may start with the final bullet of the preceding section.
    previous = None
    for t in sorted(lines, key=_xy):
        if t["type"] != "caption":
            continue
        if re.match(r"[●⚫•▪»◆]", t["text"].strip()) or (
            previous
            and previous["type"] == "list"
            and previous["regions"] == t["regions"]
            and 0 < t["bbox"][1] - previous["bbox"][1] < 1.6 * previous["size"]
            and t["bbox"][0] >= previous["bbox"][0]
            and not previous["text"].rstrip().endswith(("。", "！", "？"))
        ):
            t["type"] = "list"
        previous = t
    toc = _toc(lines)
    if not toc:
        _sidebar(lines, w)
    blocks = []
    for r in regions:
        if r["type"] == "unknown":
            r["status"] = "review"
        if r.get("inactive") or r["type"] not in MEDIA:
            continue
        members = [
            t for t in lines if t["type"] == r["type"] and t["regions"][0] == r["id"]
        ]
        if (
            not members
            and not r.get("grid")
            and any(
                overlap(r["bbox"], b["bbox"]) > 0.9 * area(r["bbox"]) for b in blocks
            )
        ):
            r["status"] = "overlap"
            continue
        blocks.append(
            {
                "type": r["type"],
                "bbox": r["bbox"],
                "regions": [r["id"]],
                "confidence": r["confidence"],
                "method": "layout",
                "status": "review"
                if any(t["status"] == "review" for t in members)
                else "pending",
                "text": "\n".join(t["text"] for t in _row_order(members)),
                "lines": members,
            }
        )
        if "grid" in r:
            blocks[-1].update(r.pop("grid"))
    blocks.extend(t for t in lines if t["type"] not in MEDIA)
    media = [t for t in blocks if t["type"] in MEDIA]
    for t in blocks:
        if t["type"] == "caption":
            x, y, r, b = t["bbox"]
            t["related_regions"] = [
                m["regions"][0]
                for m in media
                if min(r, m["bbox"][2]) > max(x, m["bbox"][0])
                and max(m["bbox"][1] - b, y - m["bbox"][3]) < h * 0.12
            ]
    main = [t for t in blocks if t["type"] not in ("header", "footer", "sidebar")]
    ordered = _row_order(main) if toc else reading_order(main, w)
    for kind in ("sidebar", "header", "footer"):
        ordered.extend(_row_order([t for t in blocks if t["type"] == kind]))
    for j, t in enumerate(ordered, 1):
        t.update(order=j, page_number=page["page_number"])
        for child in t.get("lines", []):
            child["page_number"] = page["page_number"]
    page["blocks"] = ordered
    page["status"] = (
        "partial" if page.get("errors") else ("text" if lines else "no_text")
    )


def reading_text(page):
    """Read projected text including review items. Check blocks before citing facts."""
    return "\n".join(
        t["text"].strip()
        for t in page["blocks"]
        if t["type"] in ("heading", "paragraph", "list", "toc")
    )
