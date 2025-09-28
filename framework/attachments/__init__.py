"""
File attachment handling system.

This module provides a clean, modular system for handling file attachments
in agent conversations. Files are parsed into text content and injected
directly into the LLM context.
"""

from framework.attachments.ingestion import (
    delete_attachment,
    get_attachment_content,
    ingest_file,
    save_attachment_metadata,
    search_attachment_files,
    update_attachment_metadata,
)
from framework.attachments.parsers import PARSER_REGISTRY, FileParser

__all__ = [
    "PARSER_REGISTRY",
    "FileParser",
    "ingest_file",
    "get_attachment_content",
    "save_attachment_metadata",
    "search_attachment_files",
    "delete_attachment",
    "update_attachment_metadata",
]
