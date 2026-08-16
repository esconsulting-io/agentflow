"""DOCX text extraction for knowledge ingestion."""

import docx

from framework.utils.timeout_utils import run_with_timeout


async def read_docx(file_path: str) -> tuple[str, dict]:
    """Reads a DOCX file and returns its text content with metadata."""

    def read_sync():
        doc = docx.Document(file_path)
        text_parts = []

        # Extract text from paragraphs with structure preservation
        for para in doc.paragraphs:
            text = para.text.strip()
            if not text:
                continue

            if para.style.name.startswith("Heading"):
                text_parts.append(f"\n\n## {text}\n\n")
            else:
                text_parts.append(text)

        # Extract table content
        for table_idx, table in enumerate(doc.tables):
            text_parts.append(f"\n\n--- Table {table_idx + 1} ---\n")
            for row in table.rows:
                row_cells = [cell.text.strip() for cell in row.cells]
                if any(row_cells):  # Only add non-empty rows
                    text_parts.append(" | ".join(row_cells))
            text_parts.append("\n")

        return "\n".join(text_parts), {}

    return await run_with_timeout(
        read_sync,
        timeout_type="general",
        wrap_errors=False,
    )
