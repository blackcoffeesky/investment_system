"""Extract PDF text in physical page order without source or storage concerns."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Literal

import pypdf

PARSER_ID = "datahub.pdf_text"
PARSER_VERSION = f"1+pypdf.{pypdf.__version__}"


@dataclass(frozen=True)
class PageText:
    page_number: int
    text: str
    status: Literal["text", "no_text", "failed"]
    error: str | None = None


@dataclass(frozen=True)
class DocumentText:
    sha256: str | None
    page_count: int | None
    parser_id: str
    parser_version: str
    status: Literal["complete", "open_failed", "partial"]
    pages: tuple[PageText, ...]
    error: str | None = None


def parse_pdf(source: str | Path | bytes) -> DocumentText:
    """Retain physical 1-based page numbers, even when extraction returns no text."""
    try:
        payload = source if isinstance(source, bytes) else Path(source).read_bytes()
    except OSError as exc:
        return DocumentText(None, None, PARSER_ID, PARSER_VERSION, "open_failed", (),
                            f"{type(exc).__name__}: {exc}")
    digest = sha256(payload).hexdigest()
    try:
        reader = pypdf.PdfReader(BytesIO(payload))
        count = len(reader.pages)
        if count == 0:
            raise ValueError("PDF has no pages")
    except Exception as exc:
        return DocumentText(digest, None, PARSER_ID, PARSER_VERSION, "open_failed", (),
                            f"{type(exc).__name__}: {exc}")

    pages = []
    for number in range(1, count + 1):
        try:
            text = reader.pages[number - 1].extract_text() or ""
        except Exception as exc:
            pages.append(PageText(number, "", "failed", f"{type(exc).__name__}: {exc}"))
        else:
            pages.append(PageText(number, text, "text" if text.strip() else "no_text"))
    status = "partial" if any(page.status == "failed" for page in pages) else "complete"
    return DocumentText(digest, count, PARSER_ID, PARSER_VERSION, status, tuple(pages))
