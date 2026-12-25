"""Document uploads retain full evidence without repeating expensive native extraction."""

from datetime import datetime
import hashlib

import pytest

from agentflow_core.attachments.extracted_text import extract_attachment_text
from agentflow_core.attachments.parsers import MAX_TEXT_LENGTH, ExcelParser, truncate_context_text
from agentflow_core.knowledge.sources.xlsx import read_excel

pytestmark = [pytest.mark.asyncio]


@pytest.mark.parametrize("format_name", ["docx", "docx_no_default", "docx_unnamed", "pptx", "pdf"])
async def test_office_ingestion_derives_preview_and_full_text_from_one_native_parse(tmp_path, monkeypatch, format_name):
    path = tmp_path / f"contract.{format_name.split('_')[0]}"
    body = "Ordinary contract evidence. " * (MAX_TEXT_LENGTH // 20)
    tail = "Final contract amount: 48210.55"
    if format_name.startswith("docx"):
        from docx import Document

        from agentflow_core.knowledge.sources import docx as source

        document = Document()
        if format_name == "docx_no_default":
            document.styles.element.remove(document.styles["Normal"].element)
        elif format_name == "docx_unnamed":
            from docx.oxml.ns import qn

            style = document.styles["Normal"].element
            style.remove(style.find(qn("w:name")))
        document.add_paragraph(body)
        table = document.add_table(rows=1, cols=1)
        table.cell(0, 0).text = tail
        document.save(path)
        method = "read_docx"
    elif format_name == "pptx":
        from pptx import Presentation
        from pptx.util import Inches

        from agentflow_core.knowledge.sources import pptx as source

        document = Presentation()
        slide = document.slides.add_slide(document.slide_layouts[6])
        slide.shapes.add_textbox(0, 0, Inches(8), Inches(4)).text = body + tail
        document.save(path)
        method = "read_powerpoint"
    else:
        from reportlab.pdfgen.canvas import Canvas

        from agentflow_core.attachments import parsers as source

        document = Canvas(str(path))
        # Keep ordinary visible text on each page, beyond the preview's character budget.
        for _ in range(100):
            for line in range(40):
                document.drawString(36, 760 - line * 18, "Ordinary contract evidence. " * 2)
            document.showPage()
        document.drawString(36, 760, tail)
        document.save()
        method = "read_native_document"
    calls = []
    original = getattr(source, method)

    async def extract(*args, **kwargs):
        file_path = args[-1]
        calls.append(file_path)
        return await original(*args, **kwargs)

    monkeypatch.setattr(source, method, extract)
    result = await extract_attachment_text(
        str(path),
        original_key=f"attachments/contract.{format_name}",
        original_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        file_name=path.name,
        source=None,
    )
    assert calls == [str(path)]
    assert tail in result.full_text and tail not in result.preview_text
    assert result.preview_text == truncate_context_text(result.full_text)
    assert result.preview_truncated is True


async def test_excel_full_attachment_and_kb_share_all_sheet_text_and_cell_boundaries(tmp_path, monkeypatch):
    from openpyxl import Workbook

    document = Workbook()
    sheet = document.active
    sheet.title = "Evidence"
    date_header = datetime(2026, 11, 28)
    sheet.append(["account", "contract note", date_header])
    sheet.append(["acct-000123", 'Two lines, quoted "evidence"\ncontinued', 48210.55])
    for row in range(12):
        sheet.append([f"acct-{row}", "ordinary evidence", row])
    sheet.append(["late-account", "Final contract evidence", "late mixed-type value"])
    for column in range(4, 53):
        sheet.cell(1, column, f"field-{column}")
        sheet.cell(2, column, column)
    document.create_sheet("Empty")
    document.create_sheet("Third")
    document.create_sheet("Fourth").append(["unpreviewed sheet evidence"])
    path = tmp_path / "contract.xlsx"
    document.save(path)
    document.close()
    canonical, metadata = await read_excel(str(path), max_rows=None)
    expected_preview = await ExcelParser().parse(str(path))
    from agentflow_core.attachments import parsers

    reads = []
    original = parsers.read_native_document

    async def extract(*args, **kwargs):
        reads.append(args[0])
        return await original(*args, **kwargs)

    monkeypatch.setattr(parsers, "read_native_document", extract)
    attachment = await extract_attachment_text(
        str(path),
        original_key="attachments/contract.xlsx",
        original_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        file_name=path.name,
        source=None,
    )
    assert reads == ["xlsx_snapshot"]
    assert attachment.preview_content() == {**expected_preview, "content_preview_truncated": True}
    assert attachment.full_text == canonical
    assert '"Two lines, quoted ""evidence""\ncontinued"' in attachment.full_text
    assert "48210.55" in attachment.full_text
    assert "late mixed-type value" in attachment.full_text and "late mixed-type value" not in attachment.preview_text
    assert attachment.structured == {"sheets": ["Evidence", "Empty", "Third", "Fourth"]}
    assert metadata["sheet_count"] == 4
    assert metadata["sheets"][0]["column_names"][2] == date_header
