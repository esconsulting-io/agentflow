"""PDF text, page markers, and document metadata as knowledge ingestion reads them from real files."""

from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

from pypdf import PdfWriter
import pytest
from reportlab.pdfgen import canvas

from agentflow_core.knowledge.chunking import ChunkingOverrides
from agentflow_core.knowledge.metadata_extractor import MetadataExtractor, _parse_pdf_date, extract_document_metadata
from agentflow_core.knowledge.source_files import SourceFileInput
from agentflow_core.knowledge.sources.file import FileKnowledgeSource
from agentflow_core.knowledge.sources.pdf import read_pdf

pytestmark = [pytest.mark.asyncio]


def _report(path: Path, *, encrypt: bool = False) -> None:
    output = BytesIO()
    # invariant=1 pins the embedded creation/modification dates to 2000-01-01 UTC.
    document = canvas.Canvas(output, pagesize=(612, 792), invariant=1)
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


@pytest.mark.parametrize("embedded_title", ["untitled", "Quarterly Supplier Review"])
async def test_uploaded_pdf_chunks_use_original_filename_and_keep_embedded_title(tmp_path, embedded_title):
    path = tmp_path / "staged.pdf"
    document = canvas.Canvas(str(path))
    document.setTitle(embedded_title)
    document.drawString(72, 720, "Supplier overview")
    document.save()
    original = SourceFileInput(
        document_id="review",
        object_key="knowledge_bases/example/abcd1234_review.pdf",
        source_file="abcd1234_review.pdf",
        original_filename="Supplier Review.pdf",
    )
    source = FileKnowledgeSource(
        paths=[str(path)],
        file_sources={str(path): original},
        chunking_overrides=ChunkingOverrides(chunk_size=1200, overlap=0.15),
    )

    [chunk] = [item async for item in source.load()]

    assert chunk.metadata["title"] == "Supplier Review.pdf"
    assert chunk.metadata["document_title"] == embedded_title
    assert chunk.content.startswith("[Document: Supplier Review.pdf]")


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


async def test_metadata_extractor_reads_pdf_document_properties(tmp_path, monkeypatch):
    path = tmp_path / "review.pdf"
    _report(path)

    from agentflow_core.utils import pdf_pages

    def forbid_parent_parse(*_args, **_kwargs):
        raise AssertionError("Document metadata parsing escaped the owned child")

    monkeypatch.setattr(pdf_pages, "open_pdf", forbid_parent_parse)
    metadata = await extract_document_metadata(str(path), "")
    assert {
        field: getattr(metadata, field)
        for field in (
            "page_count",
            "title",
            "author",
            "subject",
            "keywords",
            "created_date",
            "modified_date",
            "extraction_method",
        )
    } == {
        "page_count": 3,
        "title": "Quarterly Supplier Review",
        "author": "Procurement Office",
        "subject": "Supplier risk",
        "keywords": ["suppliers", "recovery"],
        "created_date": datetime(2000, 1, 1, tzinfo=timezone.utc),
        "modified_date": datetime(2000, 1, 1, tzinfo=timezone.utc),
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


@pytest.mark.parametrize("value", ["D:20231105143000+99'00'", "D:20231399000000Z", "not a date", ""])
def test_malformed_pdf_dates_record_no_date(value):
    """A document's own malformed date metadata means no date, never a failed ingestion."""
    assert _parse_pdf_date(value) is None
