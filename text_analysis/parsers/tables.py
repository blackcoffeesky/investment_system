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
            audit_grid(tab, nearby)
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


def _restore_groups(t):
    """Recover centered parent lines only over equal, repeated year runs."""
    if t["header_rows"] != 1:
        return
    cells = [c for c in t["cells"] if c["row"] == 0]
    if len(cells) != len(t["headers"]):
        return
    parts = [c["text"].strip().splitlines() or [""] for c in cells]
    years = [p[-1].strip() for p in parts]
    for i, y in enumerate(years):
        if not YEAR.fullmatch(y):
            continue
        for j in range(i + 2, len(years)):
            run = years[i:j]
            if not (
                all(YEAR.fullmatch(v) for v in run)
                and len(set(run)) == len(run)
                and run == years[j : j + len(run)]
            ):
                continue
            groups = []
            for start in (i, j):
                end = start + len(run)
                parents = [k for k in range(start, end) if len(parts[k]) > 1]
                if len(parents) != 1:
                    break
                k = parents[0]
                parent = parts[k][0].strip()
                x = cells[start]["bbox"][0]
                right = cells[end - 1]["bbox"][2]
                lines = [
                    l
                    for l in t.get("lines", [])
                    if l["text"].strip() == parent
                    and l["bbox"][1] < cells[k]["bbox"][3]
                    and x <= l["bbox"][0] < right
                ]
                if len(lines) != 1 or len(parts[k]) != 2:
                    break
                box = lines[0]["bbox"]
                if abs(box[0] + box[2] - x - right) > (right - x) / len(run):
                    break
                groups.append(
                    {
                        "parent": parent,
                        "bbox": box,
                        "columns": [start, end],
                        "years": run,
                    }
                )
            if len(groups) == 2 and groups[0]["parent"] != groups[1]["parent"]:
                t["header_evidence"] = groups
                for g in groups:
                    for k in range(*g["columns"]):
                        t["headers"][k] = [g["parent"], years[k]]
                return


def _prepare_table(t, page):
    if "original_headers" in t:
        return
    t["original_headers"] = [h[:] for h in t["headers"]]
    first = [c["text"].strip() for c in t["cells"] if not c["row"]]
    record = any(re.fullmatch(r"\d{5,6}\.[A-Za-z]+", v) for v in first) and any(
        re.fullmatch(r"\d{4}-\d\d-\d\d", v) for v in first
    )
    if record or "possible data in first row" in t["reasons"]:
        t.update(
            headers=[[] for _ in first],
            header_rows=0,
            header_state="missing",
            status="review",
        )
        if "missing header" not in t["reasons"]:
            t["reasons"].append("missing header")
    else:
        _restore_groups(t)
        t["header_state"] = (
            "suspect"
            if t.get("header_evidence") or any("header" in r for r in t["reasons"])
            else "present"
        )
    x, _, r, b = t["bbox"]
    notes = t.get("notes", [])
    t["notes"] = []
    for note in notes:
        l, y, u, _ = note["bbox"]
        blocked = any(
            o is not t
            and o.get("type") in {"figure", "table", "heading"}
            and (b - 1 <= o["bbox"][1] < y - 1 or b < o["bbox"][3] <= y + 1)
            and min(u, o["bbox"][2]) > max(l, o["bbox"][0])
            for o in page["blocks"]
        )
        if (
            not blocked
            and y - b <= page["height"] * 0.075
            and min(u, r) - max(l, x) >= 0.5 * (u - l)
        ):
            t["notes"].append(note)
        else:
            t.setdefault("unassigned_notes", []).append(note)


def _matches(prev, cur, a, b):
    if prev["bbox"][3] < a["height"] * 0.75 or len(prev["headers"]) != len(
        cur["headers"]
    ):
        return False
    if not cur["header_rows"] and not (
        any(prev["headers"]) or prev.get("candidate_headers")
    ):
        return False
    if cur["header_rows"] and cur["headers"] != prev["headers"]:
        return False

    def edges(t, page, last):
        w = page.get("width", 1)
        row = max(c["row"] for c in t["cells"]) if last else 0
        return [c["bbox"][0] / w for c in t["cells"] if c["row"] == row] + [
            t["bbox"][2] / w
        ]

    old, new = edges(prev, a, True), edges(cur, b, False)
    if len(old) != len(new) or len(old) != len(cur["headers"]) + 1:
        return False
    if (
        prev.get("title")
        and cur.get("title")
        and prev["title"] != cur["title"]
        and all(re.match(r"^(图?表|Table)\s*\d", t["title"]) for t in (prev, cur))
    ):
        return False
    # Exact outer alignment permits small internal shifts in inferred boundaries.
    tolerance = 0.02 if max(abs(old[k] - new[k]) for k in (0, -1)) < 0.002 else 0.015
    return all(abs(x - y) < tolerance for x, y in zip(old, new))


def link_pages(pages):
    """Resolve independent candidate sets, never mutate source cells."""
    groups = []
    for p in pages:
        tables = [t for t in p["blocks"] if t.get("headers") and t.get("cells")]
        for t in tables:
            _prepare_table(t, p)
        groups.append(tables)
    for i in range(1, len(pages)):
        a, b = pages[i - 1], pages[i]
        if b.get("page_number", a["page_number"] + 1) != a["page_number"] + 1:
            continue
        for cur in groups[i]:
            if cur["bbox"][1] >= b["height"] * 0.25:
                continue
            candidates = [t for t in groups[i - 1] if _matches(t, cur, a, b)]
            if not candidates:
                continue
            refs = sorted([a["page_number"], t["order"]] for t in candidates)
            cur.update(status="review", continuation_candidates=refs)
            reason = "ambiguous continuation" if len(refs) > 1 else "check continuation"
            if reason not in cur["reasons"]:
                cur["reasons"].append(reason)
            if len(refs) == 1:
                cur["possible_previous"] = refs[0]
                if not cur["header_rows"]:
                    cur["candidate_headers"] = [
                        h[:]
                        for h in (
                            candidates[0].get("candidate_headers")
                            or candidates[0]["headers"]
                        )
                    ]
                    cur["header_state"] = "candidate"


def display_headers(table):
    return [" ".join(h) or f"列{i + 1}" for i, h in enumerate(table["headers"])]


# Cell values remain source strings. Matching evidence does not validate an issuer's claims.
VALUE = re.compile(
    r"(?:[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%?|\((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%?\))$"
)
UNIT = re.compile(
    r"(?:万亿|亿|百万|千|万)?(?:美元|港元|元|吨)|(?:万|亿)股|[%％]|倍|USD m"
)


def _review(cell, reason):
    cell["status"] = "review"
    cell.setdefault("reasons", []).append(reason)


def inspect_cell(cell, header, lines):
    """Use spatially matched alternatives only as evidence. Never infer missing signs."""
    raw = cell["text"].strip()
    if raw in ("", "—", "--", "-", "N/A", "NA", "–"):
        cell["kind"] = "missing"
    elif YEAR.fullmatch(raw) and (
        raw[-1].isalpha() or header == raw or "年份" in header
    ):
        cell["kind"] = "year"
    elif re.fullmatch(r"\d{5,6}\.[A-Za-z]{1,5}", raw) or re.search(
        r"代码|ticker|code", header, re.IGNORECASE
    ):
        cell["kind"] = "code"
    elif VALUE.fullmatch(raw):
        cell["kind"] = "number"
    else:
        cell["kind"] = "text"
        if re.fullmatch(r"[+−%()\d.,\s-]+", raw):
            _review(cell, "ambiguous numeric token")
    if "\n" in raw and re.search(r"\d\s*\n\s*[-+\d(]", raw):
        _review(cell, "multiple values")
    box = cell["bbox"]
    for line in lines:
        for alt in ([line] if line["method"] == "ocr" else []) + line.get(
            "alternatives", []
        ):
            if overlap(alt["bbox"], box) < 0.5 * area(alt["bbox"]):
                continue
            if raw and alt["text"].strip() == raw:
                continue
            cell.setdefault("alternatives", []).append(
                {k: alt[k] for k in ("text", "bbox", "confidence")}
            )
            _review(cell, "OCR conflict" if raw else "OCR only")
    if cell["method"] == "ocr":
        _review(cell, "OCR only")


def audit_grid(grid, lines):
    from .pdf import broken

    headers = grid["headers"]
    paths = [tuple(h) for h in headers if h]
    if len(set(paths)) < len(paths):
        grid["reasons"].append("duplicate header paths")
        grid["status"] = "review"
    if (
        sum(
            bool(VALUE.fullmatch(h[0])) and not YEAR.fullmatch(h[0])
            for h in headers
            if h
        )
        >= 2
    ):
        grid["reasons"].append("possible data in first row")
        grid["status"] = "review"
    for c in grid["cells"]:
        header = " ".join(headers[c["column"]])
        inspect_cell(c, header, lines)
        if (
            c["row"] >= grid["header_rows"]
            and c["text"]
            and not any(
                t["method"] == "native" and overlap(c["bbox"], t["bbox"]) > 0
                for t in lines
            )
        ):
            _review(c, "no matching native line")
        if broken(c["text"]):
            _review(c, "invalid glyphs")
        if c["row"] >= grid["header_rows"]:
            if c["colspan"] > 1 and re.search(r"\d", c["text"]):
                _review(c, "merged body values")
            if (
                c["kind"] == "missing"
                and not c["text"]
                and any(
                    line["method"] == "native"
                    and line["text"].strip()
                    and overlap(line["bbox"], c["bbox"]) > 0.65 * area(line["bbox"])
                    for line in lines
                )
            ):
                _review(c, "empty cell over native content")
            if c["kind"] == "number":
                row_label = next(
                    (
                        x["text"]
                        for x in grid["cells"]
                        if x["row"] == c["row"] and x["column"] == 0
                    ),
                    "",
                )
                c["unit_candidates"] = sorted(
                    set(
                        UNIT.findall(header)
                        + UNIT.findall(row_label)
                        + UNIT.findall(c["text"])
                    )
                )
                if len(c["unit_candidates"]) > 1:
                    _review(c, "conflicting unit hints")
        if c["status"] == "review":
            grid["status"] = "review"
            if "review cells" not in grid["reasons"]:
                grid["reasons"].append("review cells")
    if len(headers) == 2 and any(re.search(r"\d", x) for x in headers[1]):
        grid["status"] = "review"
        grid["reasons"].append("possible key-value block")
    grid["unit_sources"] = [
        {"text": c["text"], "bbox": c["bbox"]}
        for c in grid["cells"]
        if (c["row"] < grid["header_rows"] or c["column"] == 0)
        and UNIT.search(c["text"])
    ]


def evidence_status(page, table, cell):
    """Compute citation eligibility without promoting local text confidence."""
    structure = table["status"]
    header = table.get("header_state", "unknown")
    units = cell.get("unit_candidates", [])
    numeric = cell.get("kind") == "number"
    native = cell.get("method") == "native"
    if "failed" in (page["status"], structure, cell["status"]):
        status = "failed"
    elif (
        page["status"] != "text"
        or structure != "ok"
        or header != "present"
        or cell["status"] != "ok"
        or not native
        or (numeric and len(units) != 1)
    ):
        status = "review"
    else:
        status = "ok"
    return dict(
        status=status,
        structure=structure,
        header=header,
        text=cell["status"],
        method=cell.get("method"),
        unit="missing" if not units else "single" if len(units) == 1 else "ambiguous",
        numeric_evidence=status == "ok"
        and numeric
        and cell["row"] >= table["header_rows"],
    )
