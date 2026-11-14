"""PDF text, page markers, and document metadata as knowledge ingestion reads them from real files."""

from io import BytesIO
from pathlib import Path

from pypdf import PdfWriter
import pytest
from reportlab.pdfgen import canvas

from framework.knowledge.metadata_extractor import MetadataExtractor
from framework.knowledge.sources.pdf import read_pdf

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _report(path: Path, *, encrypt: bool = False) -> None:
    output = BytesIO()
    document = canvas.Canvas(output, pagesize=(612, 792))
    document.setTitle("Quarterly Supplier Review")
    document.setAuthor("Procurement Office")
    document.setSubject("Supplier risk")
    document.setKeywords("suppliers,recovery")
    document.setCreator("Review builder")
    document.setProducer("Review press")
    document.drawString(72, 720, "Supplier overview")
    document.drawString(72, 700, "Second line of the overview")
    document.drawString(320, 600, "Margin note")
    document.showPage()
    document.showPage()
    document.drawString(72, 720, "Recovery commitments")
    document.save()
    if not encrypt:
        path.write_bytes(output.getvalue())
        return
    writer = PdfWriter(clone_from=BytesIO(output.getvalue()))
    writer.encrypt("reader-password")
    with path.open("wb") as encrypted:
        writer.write(encrypted)


async def test_pdf_text_keeps_page_and_line_order_and_reports_document_metadata(tmp_path):
    path = tmp_path / "review.pdf"
    _report(path)

    content, metadata = await read_pdf(str(path))

    # The blank second page contributes no marker; numbering stays physical.
    assert content == (
        "\n\n--- Page 1 ---\n\nSupplier overview\nSecond line of the overview\nMargin note\n"
        "\n\n\n--- Page 3 ---\n\nRecovery commitments\n"
    )
    assert metadata.pop("creation_date").startswith("D:")
    assert metadata.pop("modification_date").startswith("D:")
    assert metadata == {
        "page_count": 3,
        "title": "Quarterly Supplier Review",
        "author": "Procurement Office",
        "subject": "Supplier risk",
        "creator": "Review builder",
        "producer": "Review press",
    }


async def test_metadata_extractor_reads_pdf_document_properties(tmp_path):
    path = tmp_path / "review.pdf"
    _report(path)

    assert await MetadataExtractor()._extract_pdf_metadata(str(path), "") == {
        "page_count": 3,
        "title": "Quarterly Supplier Review",
        "author": "Procurement Office",
        "subject": "Supplier risk",
        "keywords": ["suppliers", "recovery"],
        "extraction_method": "pypdfium2",
    }


async def test_encrypted_and_corrupt_pdfs_fail_loudly(tmp_path):
    encrypted = tmp_path / "encrypted.pdf"
    _report(encrypted, encrypt=True)
    corrupt = tmp_path / "corrupt.pdf"
    corrupt.write_bytes(b"%PDF-1.7\n1 0 obj << /Type /Catalog >>\ntruncated")

    with pytest.raises(ValueError, match="^PDF is encrypted and cannot be read without a password$"):
        await read_pdf(str(encrypted))
    with pytest.raises(ValueError, match="^PDF is encrypted and cannot be read without a password$"):
        await MetadataExtractor()._extract_pdf_metadata(str(encrypted), "")
    with pytest.raises(RuntimeError, match="Data format error"):
        await read_pdf(str(corrupt))
