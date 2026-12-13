"""OCR region selection, extraction and native-text conflict handling."""

import re
from functools import lru_cache

from .pdf import area, broken, overlap, pixels, points

MEDIA = {"figure", "table"}


def compact(s):
    return "".join(s.split()).casefold()


@lru_cache(maxsize=1)
def _ocr():
    from rapidocr_onnxruntime import RapidOCR

    return RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)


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
