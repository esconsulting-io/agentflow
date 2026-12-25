"""DOCX text extraction for knowledge ingestion."""

from agentflow_core.document_parsing.native_parser import read_native_document


async def read_docx(file_path: str) -> tuple[str, dict]:
    """Extract document text in a killable resource-bounded process."""
    return await read_native_document("docx", file_path)
