"""
File attachment handling system.

This module provides a clean, modular system for handling file attachments
in agent conversations. Files are parsed into text content and injected
directly into the LLM context.

Metadata is stored in PostgreSQL database (attachments table).
"""

from framework.attachments.ingestion import (
    delete_attachment,
    get_attachment_content,
    get_attachment_metadata,
    ingest_file,
    link_attachment_to_message,
    save_attachment_metadata,
    search_attachment_files,
)
from framework.attachments.parsers import PARSER_REGISTRY, FileParser

__all__ = [
    "PARSER_REGISTRY",
    "FileParser",
    "ingest_file",
    "get_attachment_content",
    "get_attachment_metadata",
    "save_attachment_metadata",
    "search_attachment_files",
    "delete_attachment",
    "link_attachment_to_message",
]
