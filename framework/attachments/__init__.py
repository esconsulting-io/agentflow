"""
File attachment handling system.

This module provides a clean, modular system for handling file attachments
in agent conversations. Files are parsed into text content and injected
directly into the LLM context.

Metadata is stored in PostgreSQL database (attachments table).
"""

from framework.attachments.artifact_refs import collect_file_ids_from_artifact_content
from framework.attachments.ingestion import (
    ATTACHMENT_EXCERPT_MAX_CHARS,
    build_attachment_excerpt,
    delete_attachment,
    fetch_attachment_bytes,
    get_attachment_content,
    get_attachment_metadata,
    ingest_bytes,
    ingest_file,
    link_attachment_to_part,
    save_attachment_metadata,
    search_attachment_files,
)
from framework.attachments.parsers import PARSER_REGISTRY, FileParser
from framework.attachments.resolve import resolve_file_attachments

__all__ = [
    "ATTACHMENT_EXCERPT_MAX_CHARS",
    "PARSER_REGISTRY",
    "FileParser",
    "collect_file_ids_from_artifact_content",
    "build_attachment_excerpt",
    "ingest_file",
    "ingest_bytes",
    "fetch_attachment_bytes",
    "get_attachment_content",
    "get_attachment_metadata",
    "save_attachment_metadata",
    "search_attachment_files",
    "delete_attachment",
    "link_attachment_to_part",
    "resolve_file_attachments",
]
