"""Shared PowerPoint extraction for knowledge bases and chat attachments."""

from framework.document_parsing.native_parser import read_native_document
from framework.knowledge.sources import slide_package


async def read_powerpoint(file_path: str) -> tuple[str, dict]:
    """Extract document text in a killable resource-bounded process."""
    return await read_native_document("pptx", file_path, package_max_bytes=slide_package.MAX_PACKAGE_BYTES)
