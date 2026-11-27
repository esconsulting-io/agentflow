"""Paged reads of one knowledge-base source document for the model.

Authorization is ``framework.knowledge.run_access``: the KB must be readable by this agent run, and every refusal
returns the same NOT_FOUND as a missing document, so the model cannot tell unauthorized from absent.

Pages are line-addressed and numbered by ``framework.tools.line_pages``. The header names the document by file name or
public URL, never by a server path.
"""

from __future__ import annotations

import json
from pathlib import Path
import uuid

from config.settings import settings
from framework.context.tool_context import get_agent_id, get_tenant_id
from framework.exceptions import ToolError
from framework.knowledge.citation_locator import build_kb_document_locator, parse_kb_document_locator
from framework.knowledge.document_source import WEB_SOURCE_TYPES, resolve_document_source_type
from framework.knowledge.kb_search_model_view import UNTRUSTED_REFERENCE_CONTENT
from framework.knowledge.kb_source_objects import (
    KBSourceObjectIntegrityError,
    KBSourceObjectStoreError,
    KBSourceObjectTooLargeError,
    read_kb_source_object,
)
from framework.knowledge.run_access import require_readable_kb_document
from framework.knowledge.source_text import SourceTextReference
from framework.knowledge.sources.file import extract_file_bytes
from framework.logging.enhanced_logger import get_logger
from framework.services.s3_service import get_s3_service
from framework.tools.line_pages import render_line_page, select_line_page, split_page_lines
from framework.tools.result_serialization import READ_PAGE_CHARS
from framework.tools.tool import MAX_TOOL_EVENT_CONTENT_CHARS

logger = get_logger()

TOOL_NAME = "read_kb_document"
MAX_KB_DOCUMENT_BYTES = settings.AGENTFLOW_FILE_TOOL_MAX_KB_DOCUMENT_BYTES
_HEADER_BUDGET_CHARS = 4096
assert READ_PAGE_CHARS + _HEADER_BUDGET_CHARS <= MAX_TOOL_EVENT_CONTENT_CHARS, (
    "A knowledge-base document page must fit one tool event"
)


def _error(error_type: str, message: str, *, retryable: bool = False) -> ToolError:
    return ToolError(message=message, tool_name=TOOL_NAME, error_type=error_type, is_retryable=retryable)


def parse_kb_source(source: str) -> tuple[str, str]:
    """Split ``kb://<kb_uuid>/<document_id>`` into a canonical KB UUID and the document id."""
    try:
        kb_id, document_id = parse_kb_document_locator(source)
        return str(uuid.UUID(kb_id)), document_id
    except ValueError:
        raise _error(
            "VALIDATION_ERROR",
            "source must be a kb://<kb_id>/<document_id> URI copied unchanged from a retrieval passage",
        ) from None


async def read_kb_document_page(source: str, *, max_lines: int, start_line: int) -> str:
    """Render the page of an authorized KB document that starts at ``start_line``."""
    kb_id, document_id = parse_kb_source(source)
    tenant_id = get_tenant_id()
    if not tenant_id:
        raise _error("ACCESS_DENIED", "Reading knowledge-base documents requires a tenant context")
    record, reference = await require_readable_kb_document(
        kb_id, document_id, agent_id=get_agent_id(), tool_name=TOOL_NAME
    )
    source_file = reference["source_file"]
    web_sourced = (
        resolve_document_source_type(reference, default_source_type=record.config["source_type"]) in WEB_SOURCE_TYPES
    )
    source_text = (
        SourceTextReference.model_validate_json(reference["source_text"]) if "source_text" in reference else None
    )

    try:
        source_object = await read_kb_source_object(
            tenant_id=tenant_id,
            kb_id=kb_id,
            document_id=document_id,
            s3_key=source_text.object_key if source_text is not None else reference["s3_key"],
            max_bytes=MAX_KB_DOCUMENT_BYTES,
            expected_size_bytes=source_text.size_bytes if source_text is not None else None,
            expected_checksum_sha256=source_text.checksum_sha256 if source_text is not None else None,
            s3_service_factory=get_s3_service,
        )
    except KBSourceObjectTooLargeError as exc:
        raise _error(
            "DOCUMENT_TOO_LARGE",
            f"This document is too large to read directly ({exc.size:,} bytes). Use retrieval to find its passages.",
        ) from exc
    except KBSourceObjectIntegrityError as exc:
        logger.error(
            "KB document source failed its integrity check",
            event=f"tool.{TOOL_NAME}.failed",
            data={"kb_id": kb_id, "document_id": document_id, "error_class": type(exc).__name__, "reason": exc.reason},
        )
        raise _error(
            "SOURCE_INTEGRITY", "This document's stored source is unavailable. Refresh or re-ingest the knowledge base."
        ) from exc
    except KBSourceObjectStoreError as exc:
        logger.error(
            "KB document storage unavailable",
            event=f"tool.{TOOL_NAME}.failed",
            data={"kb_id": kb_id, "document_id": document_id, "error_class": type(exc).__name__},
            exc_info=True,
        )
        raise _error(
            "STORAGE_UNAVAILABLE", "Knowledge-base storage is temporarily unavailable. Retry shortly.", retryable=True
        ) from exc

    try:
        text = (
            source_object.content.decode("utf-8")
            if source_text is not None
            else await extract_file_bytes(source_object.content, source_name=source_file)
        )
    except Exception as exc:  # noqa: BLE001 - parser failures of every format share one model-facing outcome
        logger.error(
            "KB document text extraction failed",
            event=f"tool.{TOOL_NAME}.failed",
            data={"kb_id": kb_id, "document_id": document_id, "error_class": type(exc).__name__},
            exc_info=True,
        )
        raise _error(
            "EXTRACTION_FAILED",
            f"Text could not be extracted from this {Path(source_file).suffix or 'source'} document.",
        ) from exc

    page = select_line_page(
        split_page_lines(text), start_line=start_line, max_lines=max_lines, tool_name=TOOL_NAME, noun="document"
    )
    name = source_file if web_sourced else Path(reference.get("file_name") or source_file).name
    header = [
        f"**Knowledge Base Document:** {name}",
        f"**KB ID:** {kb_id}",
        f"**Document ID:** {reference['document_id']}",
    ]
    if page.lines:
        header.append(
            "**Citation:** "
            + json.dumps(
                {
                    "type": "kb_document",
                    "url": build_kb_document_locator(kb_id, document_id),
                    "file": name,
                    "kb_name": record.name,
                    "start_line": str(page.start_line),
                    "end_line": str(page.end_line),
                },
                ensure_ascii=False,
            )
        )
    if web_sourced:
        header.append(f"**Content trust:** {UNTRUSTED_REFERENCE_CONTENT}")
    # Model-context fitting remains owned by the executor; the source reader only chooses whole lines.
    return render_line_page(header, page)


__all__ = ["parse_kb_source", "read_kb_document_page"]
