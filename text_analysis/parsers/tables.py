"""Native table reconstruction in displayed PDF points, before reading order."""

from __future__ import annotations

import itertools
import re
from statistics import median
from time import perf_counter

from .pdf import area, overlap

YEAR = re.compile(r"(?:19|20)\d\d[AEF]?$", re.IGNORECASE)
NUMBER = re.compile(r"[(+−-]?[\d,.]+%?\)?$")


def _aligned(lines):
    """Propose borderless grids from repeated baselines and stable column anchors."""
    bands = []
    for line in sorted(lines, key=lambda t: t["bbox"][1]):
        _x, y, _r, b = line["bbox"]
        if not bands or y > bands[-1][0]:
            bands.append((y + (b - y) * 0.65, []))
        bands[-1][1].append(line)
    group = []
    for _, row in [*bands, (0, [])]:
        row.sort(key=lambda t: t["bbox"][0])
        if group:
            prev = group[-1]
            tol = median(t["size"] for t in prev)
            if (
                len(row) != len(prev)
                or row[0]["bbox"][1] - prev[0]["bbox"][1] > 3 * tol
                or any(
                    min(abs(a["bbox"][i] - b["bbox"][i]) for i in (0, 2)) > tol
                    for a, b in zip(row, prev)
                )
            ):
                if len(group) >= 3:
                    yield _grid(group)
                group = []
        if len(row) >= 3:
            group.append(row)


def _grid(rows):
    columns = list(zip(*rows))
    edges = [
        (min(t["bbox"][0] for t in col), max(t["bbox"][2] for t in col))
        for col in columns
    ]
    xs = (
        [edges[0][0]]
        + [(a[1] + b[0]) / 2 for a, b in itertools.pairwise(edges)]
        + [edges[-1][1]]
    )
    ys = [min(t["bbox"][1] for t in row) for row in rows] + [
        max(t["bbox"][3] for t in rows[-1])
    ]
    return {
        "method": "aligned",
        "bbox": [xs[0], ys[0], xs[-1], ys[-1]],
        "rows": [[t["text"].strip() for t in row] for row in rows],
        "boxes": [
            [[x, y, r, b] for x, r in itertools.pairwise(xs)]
            for y, b in itertools.pairwise(ys)
        ],
    }


def _parts(grid):
    """Repeated fiscal series following distinct stub columns indicate parallel tables."""
    rows = grid["rows"]
    width = len(rows[0])
    for k, row in enumerate(rows[:3]):
        for j in range(3, width - 2):
            years = row[1:j]
            if (
                row[0]
                and row[j]
                and not YEAR.fullmatch(row[j])
                and years == row[j + 1 :]
                and all(YEAR.fullmatch(s or "") for s in years)
                and all(
                    sum(
                        bool(re.search(r"[a-zA-Z一-龥]", r[c] or ""))
                        for r in rows[k + 1 :]
                    )
                    >= 2
                    for c in (0, j)
                )
            ):
                return k, [(0, j), (j, width)]
    skip = int(
        len(rows) > 2
        and sum(bool(c) for c in rows[0]) == 1
        and sum(bool(c) for c in rows[1]) > 1
    )
    return skip, [(0, width)]


def _build(grid, start, left, right):
    raw = [r[left:right] for r in grid["rows"][start:]]
    boxes = [r[left:right] for r in grid["boxes"][start:]]
    anchors = [box for row in boxes for box in row if box]
    bounds = [fn(b[j] for b in anchors) for j, fn in enumerate((min, min, max, max))]
    xs = [
        min((row[j][0] for row in boxes if row[j]), default=bounds[2])
        for j in range(right - left)
    ]
    ys = [min((box[1] for box in row if box), default=bounds[3]) for row in boxes]
    cells = []
    reasons = []
    occupied = set()
    for i, row in enumerate(raw):
        for j, v in enumerate(row):
            box = boxes[i][j]
            if not box:
                continue
            rs = 1 + sum(y < box[3] - 0.8 for y in ys[i + 1 :])
            cs = 1 + sum(x < box[2] - 0.8 for x in xs[j + 1 :])
            slots = {(a, b) for a in range(i, i + rs) for b in range(j, j + cs)}
            if slots & occupied:
                reasons.append("overlapping cells")
            occupied.update(slots)
            cells.append(
                {
                    "row": i,
                    "column": j,
                    "rowspan": rs,
                    "colspan": cs,
                    "bbox": box,
                    "text": v or "",
                    "method": "native",
                    "status": "ok",
                }
            )
    if len(occupied) != len(raw) * len(xs):
        reasons.append("missing cell boundaries")
    depth = 1
    for c in cells:
        if (
            c["row"] < depth
            and c["colspan"] > 1
            and c["text"]
            and depth < min(4, len(raw) - 1)
        ):
            depth = max(depth, c["row"] + 2)
    heads = [[] for _ in xs]
    for c in cells:
        if c["row"] < depth and c["text"]:
            for j in range(c["column"], c["column"] + c["colspan"]):
                heads[j].append(c["text"].replace("\n", ""))
    if any("\n" in c["text"] for c in cells if c["row"] >= depth):
        reasons.append("multiple lines per cell")
    if not all(heads):
        reasons.append("incomplete header")
    if sum(not c["text"] for c in cells) > 0.35 * len(cells):
        reasons.append("sparse grid")
    if grid["method"] == "aligned":
        reasons.append("inferred boundaries")
    if all(NUMBER.fullmatch(s or "") for s in raw[0]):
        reasons.append("numeric header")
    return {
        "bbox": bounds,
        "headers": heads,
        "header_rows": depth,
        "cells": cells,
        "grid_method": grid["method"],
        "status": "review" if reasons else "ok",
        "reasons": sorted(set(reasons)),
    }


def _reject(g, page, accepted):

    box = g["bbox"]
    rows = g["rows"]
    if any(overlap(box, a) > 0.8 * min(area(box), area(a)) for a in accepted):
        return "duplicate"
    if any(
        r["type"] == "figure" and overlap(box, r["bbox"]) > 0.7 * area(box)
        for r in page["regions"]
    ):
        return "figure overlap"
    if len(rows) < 2 or len(rows[0]) < 2:
        return "too few rows or columns"
    if area(box) > 0.92 * page["width"] * page["height"] and len(rows) <= 3:
        return "page frame"
    if any(re.search(r"[.·…]{5}", s or "") for row in rows for s in row):
        return "directory"
    if sum(sum(bool(s) for s in row) >= 2 for row in rows) < 2:
        return "insufficient text"
    if g["method"] == "aligned":
        if not any(re.search("[A-Za-z一-龥]", s) for s in rows[0]):
            return "no header"
        if (
            sum(sum(bool(NUMBER.fullmatch(s)) for s in row) >= 2 for row in rows[1:])
            < 2
        ):
            return "no aligned data"
    return ""


def recover(page):

    start = perf_counter()
    lines = page["lines"]
    regions = page["regions"]
    candidates = page["table_candidates"] = []
    accepted = []
    found = []
    grids = page.pop("grids", [])
    for g in [*grids, *_aligned([t for t in lines if t["method"] == "native"])]:
        reason = _reject(g, page, accepted)
        candidate = {
            "method": g["method"],
            "bbox": g["bbox"],
            "reason": reason,
            "status": "rejected" if reason else "accepted",
        }
        candidates.append(candidate)
        if reason:
            continue
        skip, parts = _parts(g)
        try:
            tables = [_build(g, skip, a, b) for a, b in parts]
        except (ValueError, IndexError) as exc:
            candidate.update(status="failed", reason=str(exc))
            continue
        accepted.append(g["bbox"])
        for tab in tables:
            x, y, r, b = tab["bbox"]
            nearby = [t for t in lines if t["bbox"][2] > x and t["bbox"][0] < r]
            titles = [
                t for t in nearby if y - page["height"] * 0.09 < t["bbox"][3] <= y + 1
            ]
            tab["title"] = (
                max(titles, key=lambda t: t["bbox"][3])["text"].strip()
                if titles
                else ""
            )
            if not tab["title"] and skip:
                tab["title"] = next((s for s in g["rows"][0] if s), "")
            stop = min(
                (
                    other["bbox"][1]
                    for other in grids
                    if other["bbox"][1] > b + 1
                    and other["bbox"][0] < r
                    and other["bbox"][2] > x
                ),
                default=page["height"],
            )
            tab["notes"] = [
                {"text": t["text"], "bbox": t["bbox"]}
                for t in nearby
                if b - 1 <= t["bbox"][1] < stop
                and re.match(
                    r"\s*(资料来源|数据来源|来源|注[:：]|单位[:：])", t["text"]
                )
            ]
            found.append(tab)
    for region in regions:
        if region["type"] != "table":
            continue
        box = region["bbox"]
        matches = [t for t in lines if overlap(box, t["bbox"]) > 0.5 * area(t["bbox"])]
        reason = "no reliable grid"
        if any(overlap(box, a) > 0.6 * min(area(a), area(box)) for a in accepted):
            reason = "duplicate"
        elif not matches or any(
            "@" in t["text"] or "分析师" in t["text"] for t in matches
        ):
            reason = "empty or contacts"
        elif any(
            r["type"] == "figure" and overlap(box, r["bbox"]) > 0.7 * area(box)
            for r in regions
        ):
            reason = "figure overlap"
        region["inactive"] = reason != "no reliable grid"
        candidates.append(
            {
                "bbox": box,
                "method": "layout",
                "status": "rejected" if region["inactive"] else "failed",
                "reason": reason,
            }
        )
        if not region["inactive"]:
            region["grid"] = {
                "status": "failed",
                "reasons": [reason],
                "cells": [],
                "headers": [],
            }
    for grid in found:
        regions.append(
            {
                "id": len(regions) + 1,
                "type": "table",
                "bbox": grid["bbox"],
                "confidence": None,
                "grid": grid,
            }
        )
    page["timings"]["recover"] = perf_counter() - start


def link_pages(pages):
    """Record candidate continuations, retaining both physical grids and their headers."""
    for a, b in itertools.pairwise(pages):
        for prev in a["blocks"]:
            if not prev.get("headers") or prev["bbox"][3] < a["height"] * 0.75:
                continue
            for cur in b["blocks"]:
                if (
                    cur.get("headers") == prev["headers"]
                    and cur["bbox"][1] < b["height"] * 0.25
                ):
                    cur["possible_previous"] = [a["page_number"], prev["order"]]
                    cur["status"] = "review"
                    cur["reasons"].append("check continuation")
