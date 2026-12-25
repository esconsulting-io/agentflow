"""Excel text extraction for knowledge ingestion (.xlsx, .xls)."""

from agentflow_core.document_parsing.native_parser import read_native_document


async def read_excel(file_path: str, max_rows: int | None = 1000) -> tuple[str, dict]:
    """Extract document text in a killable resource-bounded process."""
    return await read_native_document("xlsx", file_path, max_rows=max_rows)
