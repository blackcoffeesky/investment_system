"""Frozen structured parser and incrementally executed report ingestion."""

from functools import lru_cache
from hashlib import sha256
from importlib.metadata import distribution, version
from pathlib import Path

from .images import render_images
from .parsers.layout import parse_document

PARSER_ID = "text_analysis.layout"
PARSER_VERSION = "1"
_DEPENDENCIES = {
    "PyMuPDF": "2.2",
    "rapid-layout": "1.2.1",
    "rapidocr-onnxruntime": "1.4.4",
    "onnxruntime": "1.32.0",
    "numpy": "2.5.5",
    "opencv-python": "5.1.0.95",
    "Pillow": "13.0.0",
    "pyclipper": "1.4.0",
    "shapely": "2.2.0",
}
_MODELS = {
    "rapid-layout": {
        "layout_cdla.onnx": "25b1f27ec56aa932a48f30cbd6293c358a156280f4b20b0a973bab210c39f62c",
    },
    "rapidocr-onnxruntime": {
        "ch_PP-OCRv4_det_infer.onnx": "d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9",
        "ch_PP-OCRv4_rec_infer.onnx": "48fc40f24f6d2a207a2b1091d3437eb3cc3eb6b676dc3ef9c37384005483683b",
        "ch_ppocr_mobile_v2.0_cls_infer.onnx": "e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c",
    },
}


@lru_cache(maxsize=1)
def _check_runtime():
    for package, expected in _DEPENDENCIES.items():
        if version(package) != expected:
            raise ValueError(
                f"{package} must be {expected} for parser {PARSER_VERSION}"
            )
    for package, hashes in _MODELS.items():
        dist = distribution(package)
        for name, expected in hashes.items():
            matches = [p for p in dist.files or () if p.name == name]
            if not matches:
                # Some RapidLayout wheels fetch the model on first initialization.
                if package == "rapid-layout":
                    matches = [Path("rapid_layout/models") / name]
                else:
                    raise ValueError(f"{package} is missing {name}")
            path = Path(str(dist.locate_file(matches[0])))
            if not path.is_file() or sha256(path.read_bytes()).hexdigest() != expected:
                raise ValueError(f"missing or unexpected model: {path}")


def config():
    return {
        "dependencies": dict(_DEPENDENCIES),
        "models": {k: dict(v) for k, v in _MODELS.items()},
        "layout": "CDLA CPU threshold 0.4 two threads",
        "ocr": "CPU two threads",
        "layout_edge_px": 1200,
        "extraction": "clip-3x-v1",
    }


def parse(data: bytes, digest: str):
    """Return the complete in-memory write set without publishing files."""
    if sha256(data).hexdigest() != digest:
        raise ValueError("original checksum mismatch")
    _check_runtime()
    import pymupdf

    content: dict[str, bytes] = {}

    def receive(record, payload):
        content.setdefault(record["image_sha256"], payload)
        return record

    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        doc = parse_document(pdf, digest)
        doc["parser_version"] = PARSER_VERSION
        render_images(pdf, doc, receive)
    return doc, content
