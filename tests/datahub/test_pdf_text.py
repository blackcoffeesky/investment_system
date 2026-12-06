from io import BytesIO
from unittest.mock import patch

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from datahub.parsers import pdf_text


def _fixture():
    writer = PdfWriter()
    for graphics in (b"BT /F1 12 Tf 20 30 Td (Page one 123) Tj ET", None,
                     b"0 0 20 20 re f"):
        page = writer.add_blank_page(100, 100)
        if graphics is not None:
            stream = DecodedStreamObject()
            stream.set_data(graphics)
            page[NameObject("/Contents")] = writer._add_object(stream)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): DictionaryObject({
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            })}),
        })
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def test_pdf_identity_pages_and_document_open_failure():
    from pathlib import Path
    from tempfile import TemporaryDirectory

    payload = _fixture()
    result = pdf_text.parse_pdf(payload)
    assert result.status == "complete" and result.page_count == 3
    assert [(p.page_number, p.status) for p in result.pages] == [
        (1, "text"), (2, "no_text"), (3, "no_text")]
    assert result.pages[0].text == "Page one 123"
    with TemporaryDirectory() as d:
        for name in ("original.pdf", "renamed.pdf"):
            path = Path(d) / name
            path.write_bytes(payload)
            assert pdf_text.parse_pdf(path) == result
        missing = pdf_text.parse_pdf(Path(d) / "missing.pdf")
        assert missing.status == "open_failed" and missing.sha256 is None and missing.error
    failure = pdf_text.parse_pdf(b"%PDF-1.7\ntruncated")
    assert failure.status == "open_failed" and failure.page_count is None
    assert not failure.pages and failure.error


def test_pdf_preserves_pages_after_extraction_error():
    from pypdf import PageObject

    original = PageObject.extract_text
    calls = 0

    def extract(page):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError("fixture damaged page")
        return original(page)

    with patch.object(PageObject, "extract_text", extract):
        result = pdf_text.parse_pdf(_fixture())
    assert result.status == "partial" and result.page_count == 3
    assert [page.page_number for page in result.pages] == [1, 2, 3]
    assert result.pages[1].status == "failed" and "fixture damaged page" in result.pages[1].error
    assert result.pages[2].status == "no_text"
