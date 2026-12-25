"""Normal Office uploads that exceed the declared expansion budget are rejected before heavy parsing."""

import pytest

from agentflow_core.attachments.parsers import AttachmentParseError, DocxParser, ExcelParser
from agentflow_core.document_parsing import native_parser, office_package
from agentflow_core.knowledge.sources.docx import read_docx
from agentflow_core.knowledge.sources.xlsx import read_excel

pytestmark = [pytest.mark.asyncio]


@pytest.mark.parametrize(
    "format_name,channel",
    [
        ("docx", "knowledge"),
        ("xlsx", "knowledge"),
        ("docx", "attachment"),
        ("xlsx", "attachment"),
        ("pptx", "metadata"),
    ],
)
async def test_office_expansion_budget_is_checked_before_parser(tmp_path, monkeypatch, format_name, channel):
    path = tmp_path / f"ordinary-source.{format_name}"
    if format_name == "docx":
        import docx

        document = docx.Document()
        document.add_paragraph("Ordinary contract evidence")
        document.save(path)
    elif format_name == "pptx":
        from pptx import Presentation
        from pptx.util import Inches

        document = Presentation()
        slide = document.slides.add_slide(document.slide_layouts[6])
        slide.shapes.add_textbox(0, 0, Inches(5), Inches(1)).text = "Ordinary metadata evidence"
        document.save(path)
    else:
        from openpyxl import Workbook

        document = Workbook()
        document.active.append(["Ordinary contract evidence"])
        document.save(path)
        document.close()
    # Lower the declared budget for an ordinary valid package; no harmful archive or expansion is constructed.
    monkeypatch.setattr(native_parser, "MAX_EXPANDED_PACKAGE_BYTES", 1)
    expected_error = office_package.OfficePackageError if channel in ("knowledge", "metadata") else AttachmentParseError
    with pytest.raises(expected_error, match="Office expanded package exceeds the extraction limit"):
        if channel == "knowledge":
            await (read_docx(str(path)) if format_name == "docx" else read_excel(str(path)))
        elif channel == "metadata":
            await native_parser.run_native_parser("document_metadata", str(path), content="Ordinary metadata evidence")
        else:
            selected = DocxParser() if format_name == "docx" else ExcelParser()
            await selected.parse_full(str(path))
