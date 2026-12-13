"""File-based visual evidence. No page store or SQLite required."""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os


def _validate(root, record):
    path = (root / record["image_path"]).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise FileNotFoundError(f"{record['evidence_id']}: missing image {path}")
    if sha256(path.read_bytes()).hexdigest() != record["image_sha256"]:
        raise ValueError(f"{record['evidence_id']}: image checksum mismatch")
    return record


def _publish(root, record, data):
    target = root / record["image_path"]
    if not target.resolve().is_relative_to(root.resolve()):
        raise ValueError("invalid evidence path")
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=target.parent) as work:
            tmp = Path(work) / "image.png"
            tmp.write_bytes(data)
            try:
                os.link(tmp, target)
            except FileExistsError:
                pass
    return _validate(root, record)


def _key(identity, number, box, version):
    fields = [*identity, number, [round(v * 10) for v in box], version]
    return (
        "img-" + sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()
    )


def _identity(doc):
    return doc["sha256"], doc["parser_id"], doc["parser_version"]


def resolve_image(doc, root, evidence_id):
    """Validate a reference within one document and parser version."""
    for r in doc["images"]:
        if r["evidence_id"] == evidence_id:
            if (
                _identity(doc) != _identity(r)
                or _key(
                    _identity(doc),
                    r["page_number"],
                    r["crop_bbox"],
                    r["extraction_version"],
                )
                != evidence_id
            ):
                raise ValueError("wrong document, version or geometry")
            return _validate(Path(root), r)
    raise ValueError("unknown image evidence")


def render_images(pdf, doc, receive):
    """Render once, passing each evidence record and its PNG to the caller."""
    import pymupdf as fitz
    from .parsers.pdf import render_region

    version = f"clip-3x-v1-{fitz.__version__}"
    records = {}
    for page in doc["pages"]:
        n = page["page_number"]
        for b in page["blocks"]:
            target = b if b["type"] == "figure" else b.get("review_image")
            if not target:
                continue
            box = [round(v, 1) for v in target["crop_bbox"]]
            key = _key(_identity(doc), n, box, version)
            try:
                if key not in records:
                    data, size = render_region(pdf[n - 1], box)
                    checksum = sha256(data).hexdigest()
                    r = dict(
                        sha256=doc["sha256"],
                        parser_id=doc["parser_id"],
                        parser_version=doc["parser_version"],
                        page_number=n,
                        order=b["order"],
                        crop_bbox=box,
                        pixel_size=size,
                        purpose=target.get("purpose", "figure"),
                        extraction_version=version,
                        evidence_id=key,
                        image_sha256=checksum,
                    )
                    records[key] = receive(r, data)
                target.update(records[key])
            except Exception as exc:
                message = f"{doc['sha256']} P{n} {key}: {exc}"
                page["errors"].append(message)
                page["status"] = "partial"
                target.update(status="failed", error=message)
    doc["images"] = list(records.values())


def publish_images(pdf, doc, root):
    """Explicit file export of the same rendered evidence."""
    root = Path(root)
    previous = {}
    manifest = root / "document.json"
    if manifest.is_file():
        saved = json.loads(manifest.read_text(encoding="utf8"))
        if _identity(saved) != _identity(doc):
            raise ValueError("use a separate directory per PDF and parser version")
        previous = {r["evidence_id"]: r["image_sha256"] for r in saved["images"]}

    def receive(record, data):
        digest = record["image_sha256"]
        key = record["evidence_id"]
        if key in previous and previous[key] != digest:
            raise ValueError("render changed for existing evidence")
        return _publish(root, dict(record, image_path=f"images/{digest}.png"), data)

    render_images(pdf, doc, receive)


def markdown(doc):
    from .parsers.tables import display_headers

    for page in doc["pages"]:
        yield f"## P{page['page_number']}"
        for b in page["blocks"]:
            target = b.get("review_image", b)
            if target.get("image_path"):
                yield f"![{target['purpose']} {target['evidence_id']}]({target['image_path']})"
            elif target.get("error"):
                yield target["error"]
            elif b["type"] == "table" and b.get("headers"):

                def row(values):
                    return (
                        "|"
                        + "|".join(
                            s.replace("|", r"\|").replace("\n", "<br>") for s in values
                        )
                        + "|"
                    )

                yield f"表格 · {b['status']} · {b['header_state']}"
                width = max(len(b["headers"]), max(c["column"] for c in b["cells"]) + 1)
                headers = display_headers(b)
                if width != len(headers):
                    yield "列数不一致，以下仅按原始列号展示，字段归属待复核。"
                    headers = [f"列{i + 1}" for i in range(width)]
                rows = [row(headers), row(["---"] * width)]
                cells = {}
                for c in b["cells"]:
                    if c["row"] >= b["header_rows"]:
                        cells.setdefault(c["row"], [""] * width)[c["column"]] = c[
                            "text"
                        ]
                yield "\n".join(rows + [row(cells[i]) for i in sorted(cells)])
            elif b["type"] not in ("footer", "header", "figure"):
                yield b["text"]


def export_document(data: bytes, root):
    """Export one self-contained document directory from verified bytes."""
    import pymupdf as fitz
    from .parsers.layout import parse_document

    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    with fitz.open(stream=data, filetype="pdf") as pdf:
        doc = parse_document(pdf, sha256(data).hexdigest())
        publish_images(pdf, doc, root)
    with TemporaryDirectory(dir=root) as work:
        for name, content in [
            ("reading.md", "\n\n".join(markdown(doc))),
            ("document.json", json.dumps(doc, ensure_ascii=False)),
        ]:
            tmp = Path(work) / name
            tmp.write_text(content, encoding="utf8")
            os.replace(tmp, root / name)
    return doc
