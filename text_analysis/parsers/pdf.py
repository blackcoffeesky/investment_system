"""PDF geometry and rendering. All public boxes use displayed page points."""

from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PIL.Image import Image

import re
from math import ceil, floor
from time import perf_counter


def pixels(box, width, height, size):
    """Round outwards within the rendered image, including fractional page edges."""
    w, h = size
    x, y, right, bottom = box
    return (
        max(0, floor(x * w / width)),
        max(0, floor(y * h / height)),
        min(w, ceil(right * w / width)),
        min(h, ceil(bottom * h / height)),
    )


def points(box, width, height, size):
    w, h = size
    return [
        round(v * (width / w if i % 2 == 0 else height / h), 3)
        for i, v in enumerate(box)
    ]


def _lines(page, fitz):
    # Keep span boundaries across gutters even when the PDF encodes one line.
    for block in page.get_text("dict", flags=0)["blocks"]:
        for line in block["lines"]:
            current: dict | None = None
            for span in line["spans"]:
                rect = fitz.Rect(span["bbox"]) * page.rotation_matrix
                size = span["size"]
                if not span["text"].strip() and not current:
                    continue
                if (
                    current
                    and rect.x0 - current["bbox"][2] > max(size, current["size"]) * 1.6
                ):
                    yield current
                    current = None
                if current is None:
                    current = {
                        "text": "",
                        "bbox": list(rect),
                        "size": size,
                        "method": "native",
                    }
                current["text"] += span["text"]
                current["size"] = max(size, current["size"])
                current["bbox"] = list(fitz.Rect(current["bbox"]) | rect)
            if current:
                yield current


def render(page, long_edge=1200):
    import pymupdf as fitz
    from PIL import Image

    rect = page.rect
    scale = long_edge / max(rect.width, rect.height)
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def read_pages(data: bytes) -> Iterator[tuple[dict, list, Image | None]]:
    import pymupdf as fitz

    with fitz.open(stream=data, filetype="pdf") as doc:
        yield from document_pages(doc)


def document_pages(doc):
    import pymupdf as fitz

    for number in range(len(doc)):
        try:
            page = doc[number]
            info: dict = {
                "page_number": number + 1,
                "width": page.rect.width,
                "height": page.rect.height,
                "rotation": page.rotation,
            }
        except Exception as exc:  # noqa: BLE001 - retain the page and record backend failures
            yield {"page_number": number + 1, "errors": [repr(exc)]}, [], None
            continue
        info["errors"] = []
        try:
            lines = list(_lines(page, fitz))
        except Exception as exc:  # noqa: BLE001 - retain the page and record backend failures
            lines = []
            info["errors"].append("native: " + repr(exc))
        try:
            image = render(page)
        except Exception as exc:  # noqa: BLE001 - retain the page and record backend failures
            image = None
            info["errors"].append("render: " + repr(exc))
        try:
            info["art"] = artwork(page, fitz)
        except Exception as exc:
            info["errors"].append("artwork: " + repr(exc))
        started = perf_counter()
        grids = info["grids"] = []
        try:
            for table in page.find_tables().tables:
                grids.append(
                    {
                        "bbox": list(table.bbox),
                        "method": "ruled",
                        "rows": table.extract(),
                        "boxes": [
                            [list(c) if c else None for c in row.cells]
                            for row in table.rows
                        ],
                    }
                )
        except Exception as exc:  # noqa: BLE001 - keep native text when detection fails
            info["errors"].append("grid: " + repr(exc))
        info["timings"] = {"detect": perf_counter() - started}
        yield info, lines, image


def overlap(a, b):
    return max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(
        0, min(a[3], b[3]) - max(a[1], b[1])
    )


def area(a):
    return max(0.001, (a[2] - a[0]) * (a[3] - a[1]))


def broken(s):
    return bool(
        re.search(
            r"[\x00-\x08\x0e-\x1f\ufffd\ue000-\uf8ff]|/[a-z]+\.tab|[\u0c00-\u1bff]{2,}",
            s,
        )
    )


def artwork(page, fitz):
    def display(rect):
        return list(fitz.Rect(rect) * page.rotation_matrix)

    items = [
        dict(method="bitmap", bbox=display(i["bbox"]), digest=i["digest"].hex())
        for i in page.get_image_info(hashes=True)
    ]
    paths = page.get_drawings()
    for box in page.cluster_drawings(drawings=paths):
        if (
            box.width >= 12
            and box.height >= 12
            and sum(box.contains(d["rect"]) for d in paths) >= 3
        ):
            items.append(dict(method="vector", bbox=display(box)))
    return items


def render_region(page, box, scale=3):
    """Render one display-space clip, independent of the layout raster."""
    import pymupdf as fitz

    rect = fitz.Rect(box) & page.rect
    if rect.is_empty or rect.is_infinite:
        raise ValueError("empty PDF clip")
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=rect, alpha=False)
    return pix.tobytes("png"), [pix.width, pix.height]
