# pyright: reportOptionalMemberAccess=false
"""PDF text extraction for knowledge ingestion."""

from framework.utils.timeout_utils import run_with_timeout


async def read_pdf(file_path: str) -> tuple[str, dict]:
    """Reads a PDF file and returns its text content with metadata."""

    def read_sync() -> tuple[str, dict]:
        import fitz  # PyMuPDF

        doc = fitz.open(file_path)
        text_parts = []
        metadata = {
            "page_count": len(doc),
            "title": doc.metadata.get("title", ""),
            "author": doc.metadata.get("author", ""),
            "subject": doc.metadata.get("subject", ""),
            "creator": doc.metadata.get("creator", ""),
            "producer": doc.metadata.get("producer", ""),
            "creation_date": doc.metadata.get("creationDate", ""),
            "modification_date": doc.metadata.get("modDate", ""),
        }

        for page_num in range(len(doc)):
            page = doc.load_page(page_num)
            page_text = page.get_text()
            if page_text.strip():  # Only add non-empty pages
                # Add page information for better chunking
                text_parts.append(f"\n\n--- Page {page_num + 1} ---\n\n{page_text}")

        doc.close()
        return "\n".join(text_parts), metadata

    return await run_with_timeout(
        read_sync,
        timeout_type="general",
        wrap_errors=False,
    )
