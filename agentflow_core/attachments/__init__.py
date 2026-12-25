"""
File attachment handling system.

This module provides a clean, modular system for handling file attachments
in agent conversations. Files are parsed into text content and injected
directly into the LLM context.

Metadata is stored in PostgreSQL database (attachments table).
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

from agentflow_core.attachment_policy import (
    ATTACHMENT_ERROR_IMAGE_TOO_LARGE_FOR_VISION,
    ATTACHMENT_ERROR_PARSE_FAILED,
    ATTACHMENT_ERROR_PROCESSING_FAILED,
    ATTACHMENT_STATUS_PROCESSING,
    ATTACHMENT_STATUS_READY,
    ATTACHMENT_STATUS_UNAVAILABLE,
    MAX_ATTACHMENT_CONTEXT_TOKENS,
    MAX_ATTACHMENT_FILE_COUNT,
    MAX_ATTACHMENT_FILE_SIZE_BYTES,
    AttachmentProcessingStatus,
    attachment_policy_payload,
    validate_attachment_file_id,
)
from agentflow_core.attachments.artifact_refs import collect_file_ids_from_artifact_content

if TYPE_CHECKING:
    from agentflow_core.attachments.ingestion import (
        ATTACHMENT_EXCERPT_MAX_CHARS,
        build_attachment_excerpt,
        count_attachment_files,
        delete_attachment,
        fetch_attachment_bytes,
        get_attachment_content,
        get_attachment_metadata,
        ingest_bytes,
        ingest_file,
        link_attachment_to_part,
        save_attachment_metadata,
        search_attachment_files,
        search_attachment_page,
        update_attachment_metadata,
    )
    from agentflow_core.attachments.parsers import PARSER_REGISTRY, FileParser
    from agentflow_core.attachments.resolve import resolve_file_attachments

__all__ = [
    "ATTACHMENT_EXCERPT_MAX_CHARS",
    "PARSER_REGISTRY",
    "FileParser",
    "collect_file_ids_from_artifact_content",
    "build_attachment_excerpt",
    "count_attachment_files",
    "ATTACHMENT_ERROR_PARSE_FAILED",
    "ATTACHMENT_ERROR_PROCESSING_FAILED",
    "ATTACHMENT_ERROR_IMAGE_TOO_LARGE_FOR_VISION",
    "ATTACHMENT_STATUS_PROCESSING",
    "ATTACHMENT_STATUS_READY",
    "ATTACHMENT_STATUS_UNAVAILABLE",
    "AttachmentProcessingStatus",
    "MAX_ATTACHMENT_CONTEXT_TOKENS",
    "MAX_ATTACHMENT_FILE_COUNT",
    "MAX_ATTACHMENT_FILE_SIZE_BYTES",
    "validate_attachment_file_id",
    "attachment_policy_payload",
    "ingest_file",
    "ingest_bytes",
    "fetch_attachment_bytes",
    "get_attachment_content",
    "get_attachment_metadata",
    "save_attachment_metadata",
    "update_attachment_metadata",
    "search_attachment_files",
    "search_attachment_page",
    "delete_attachment",
    "link_attachment_to_part",
    "resolve_file_attachments",
]


# Importing upload policy or OOXML admission must not initialize storage, vision or the parser registry.
_LAZY_MODULES = {
    "ATTACHMENT_EXCERPT_MAX_CHARS": "agentflow_core.attachments.ingestion",
    "build_attachment_excerpt": "agentflow_core.attachments.ingestion",
    "count_attachment_files": "agentflow_core.attachments.ingestion",
    "delete_attachment": "agentflow_core.attachments.ingestion",
    "fetch_attachment_bytes": "agentflow_core.attachments.ingestion",
    "get_attachment_content": "agentflow_core.attachments.ingestion",
    "get_attachment_metadata": "agentflow_core.attachments.ingestion",
    "ingest_bytes": "agentflow_core.attachments.ingestion",
    "ingest_file": "agentflow_core.attachments.ingestion",
    "link_attachment_to_part": "agentflow_core.attachments.ingestion",
    "save_attachment_metadata": "agentflow_core.attachments.ingestion",
    "search_attachment_files": "agentflow_core.attachments.ingestion",
    "search_attachment_page": "agentflow_core.attachments.ingestion",
    "update_attachment_metadata": "agentflow_core.attachments.ingestion",
    "PARSER_REGISTRY": "agentflow_core.attachments.parsers",
    "FileParser": "agentflow_core.attachments.parsers",
    "resolve_file_attachments": "agentflow_core.attachments.resolve",
}


def __getattr__(name: str) -> Any:
    module = _LAZY_MODULES.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module), name)
    globals()[name] = value
    return value
