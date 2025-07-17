"""
File attachment handling system.

This module provides a clean, modular system for handling file attachments
in agent conversations. Files are parsed into text content and injected
directly into the LLM context.
"""

from .parsers import PARSER_REGISTRY, FileParser
from .ingestion import (
    ingest_file, 
    get_attachment_content, 
    save_attachment_metadata, 
    search_attachment_files,
    delete_attachment,
    update_attachment_metadata
)

__all__ = [
    "PARSER_REGISTRY",
    "FileParser", 
    "ingest_file",
    "get_attachment_content",
    "save_attachment_metadata",
    "search_attachment_files",
    "delete_attachment",
    "update_attachment_metadata"
] 