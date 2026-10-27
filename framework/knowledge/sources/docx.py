"""DOCX text extraction for knowledge ingestion."""

from collections.abc import Iterator

import docx
from docx.document import Document as DocxDocument
from docx.oxml.ns import qn
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.oxml.xmlchemy import BaseOxmlElement
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph

from framework.utils.timeout_utils import run_with_timeout


def _document_blocks(container: BaseOxmlElement, parent: DocxDocument | _Cell) -> Iterator[Paragraph | Table]:
    """Unwrap selected block content, excluding control properties and unused choices."""
    for element in container:
        if isinstance(element, CT_P):
            yield Paragraph(element, parent)
        elif isinstance(element, CT_Tbl):
            yield Table(element, parent)
        elif element.tag == qn("w:sdt"):
            selected = element.find(qn("w:sdtContent"))
            if selected is not None:
                yield from _document_blocks(selected, parent)


async def read_docx(file_path: str) -> tuple[str, dict]:
    """Reads a DOCX file and returns its text content with metadata."""

    def read_sync():
        doc = docx.Document(file_path)
        table_number = 0

        def block_text(container: BaseOxmlElement, parent: DocxDocument | _Cell) -> str:
            nonlocal table_number
            text_parts = []
            for block in _document_blocks(container, parent):
                if isinstance(block, Paragraph):
                    text = block.text.strip()
                    if not text:
                        continue
                    if block.style.name.startswith("Heading"):
                        text_parts.append(f"\n\n## {text}\n\n")
                    else:
                        text_parts.append(text)
                else:
                    table_number += 1
                    text_parts.append(f"\n\n--- Table {table_number} ---\n")
                    for row_number, row in enumerate(block.rows, 1):
                        if any(cell.xpath("./w:tbl|./w:sdt") for cell in row._tr.tc_lst):
                            # Multiline cell blocks need coordinates; flattening them into
                            # pipe-separated columns loses their order and ownership.
                            column = row.grid_cols_before + 1
                            for element in row._tr.tc_lst:
                                cell = _Cell(element, block)
                                text = block_text(element, cell)
                                span = cell.grid_span
                                if text:
                                    label = f"column {column}" if span == 1 else f"columns {column}-{column + span - 1}"
                                    text_parts.append(f"Row {row_number}, {label}:\n{text}")
                                column += span
                        else:
                            row_cells = [cell.text.strip() for cell in row.cells]
                            if any(row_cells):
                                text_parts.append(" | ".join(row_cells))
                    text_parts.append("\n")
            return "\n".join(text_parts)

        return block_text(doc.element.body, doc), {}

    return await run_with_timeout(
        read_sync,
        timeout_type="general",
        wrap_errors=False,
    )
