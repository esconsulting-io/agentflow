"""Paged reads of one knowledge-base source document for the model.

Authorization mirrors retrieval's KB resolution and the document viewer: the KB must be inside the signed runtime
entitlement and the run-scoped allowlist, assigned to the calling agent, and readable by the requesting user. Every
refusal returns the same NOT_FOUND as a missing document, so the model cannot tell unauthorized from absent.

A page is at most ``READ_PAGE_CHARS`` of whole extracted lines. Its header carries ``Next: start_line=K`` before the
``Lines`` range (and repeats it as the last line) so the executor's context fit, and any later preview, keep the
continuation. The header names the document by file name or public URL, never by a server path.
"""

from __future__ import annotations

from pathlib import Path
import uuid

from config.settings import settings
from framework.context.tool_context import (
    get_agent_id,
    get_auth_principal,
    get_is_tenant_admin,
    get_knowledge_bases,
    get_tenant_id,
    get_user_id,
)
from framework.database.connection import get_database
from framework.exceptions import ToolError
from framework.execution.scoped_runtime import runtime_managed_file_is_enabled, runtime_resource_is_enabled
from framework.knowledge.access_policy import can_read_knowledge_base
from framework.knowledge.citation_locator import parse_kb_document_locator
from framework.knowledge.document_source import WEB_SOURCE_TYPES, resolve_document_source_type
from framework.knowledge.kb_document_lookup import lookup_kb_document_reference
from framework.knowledge.kb_lookup import list_knowledge_bases
from framework.knowledge.kb_search_model_view import UNTRUSTED_REFERENCE_CONTENT
from framework.knowledge.kb_source_objects import (
    KBSourceObjectIntegrityError,
    KBSourceObjectStoreError,
    KBSourceObjectTooLargeError,
    read_kb_source_object,
)
from framework.knowledge.scope_policy import runtime_principal_can_read_owner
from framework.knowledge.source_text import SourceTextReference
from framework.knowledge.sources.file import extract_file_bytes
from framework.logging.enhanced_logger import get_logger
from framework.services.s3_service import get_s3_service
from framework.tools.result_serialization import READ_PAGE_CHARS, largest_fitting_window
from framework.tools.tool import MAX_TOOL_EVENT_CONTENT_CHARS

logger = get_logger()

TOOL_NAME = "read_kb_document"
MAX_KB_DOCUMENT_BYTES = settings.AGENTFLOW_FILE_TOOL_MAX_KB_DOCUMENT_BYTES
# Long extracted lines are split so every line fits well inside half a page and pages stay line-aligned.
MAX_KB_DOCUMENT_LINE_CHARS = 1024
_HEADER_BUDGET_CHARS = 4096
assert READ_PAGE_CHARS + _HEADER_BUDGET_CHARS <= MAX_TOOL_EVENT_CONTENT_CHARS, (
    "A knowledge-base document page must fit one tool event"
)

KB_DOCUMENT_NOT_FOUND_MESSAGE = (
    "KB document not found. Pass the source of a retrieval passage unchanged; never build a kb:// URI from a "
    "filename or slug."
)


def _error(error_type: str, message: str, *, retryable: bool = False) -> ToolError:
    return ToolError(message=message, tool_name=TOOL_NAME, error_type=error_type, is_retryable=retryable)


def _not_found(reason: str, *, kb_id: str, document_id: str) -> ToolError:
    logger.info(
        "KB document read refused",
        event=f"tool.{TOOL_NAME}.refused",
        data={"kb_id": kb_id, "document_id": document_id, "reason": reason},
    )
    return _error("NOT_FOUND", KB_DOCUMENT_NOT_FOUND_MESSAGE)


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


def _source_lines(text: str) -> list[str]:
    return [
        line[start : start + MAX_KB_DOCUMENT_LINE_CHARS] if line else line
        for line in text.splitlines()
        for start in range(0, max(len(line), 1), MAX_KB_DOCUMENT_LINE_CHARS)
    ]


def _render_page(
    *,
    name: str,
    kb_id: str,
    document_id: str,
    web_sourced: bool,
    start_line: int,
    page_lines: list[str],
    total_lines: int,
) -> str:
    end_line = start_line + len(page_lines) - 1
    next_line = f"**Next:** start_line={end_line + 1}" if end_line < total_lines else None
    header = [f"**Knowledge Base Document:** {name}", f"**KB ID:** {kb_id}", f"**Document ID:** {document_id}"]
    if web_sourced:
        header.append(f"**Content trust:** {UNTRUSTED_REFERENCE_CONTENT}")
    if next_line is not None:
        header.append(next_line)
    header.extend([f"**Lines:** {start_line}-{end_line} of {total_lines}", "", "**Content:**", "\n".join(page_lines)])
    if next_line is not None:
        header.extend(["", next_line])
    return "\n".join(header)


async def read_kb_document_page(source: str, *, max_lines: int, start_line: int) -> str:
    """Render the page of an authorized KB document that starts at ``start_line``."""
    kb_id, document_id = parse_kb_source(source)
    agent_id = get_agent_id()
    if not agent_id:
        raise _error("ACCESS_DENIED", "Reading knowledge-base documents requires an agent execution context")
    tenant_id = get_tenant_id()
    if not tenant_id:
        raise _error("ACCESS_DENIED", "Reading knowledge-base documents requires a tenant context")

    principal = get_auth_principal()
    if not runtime_resource_is_enabled(
        principal, resource_type="knowledge_base", resource_name=kb_id, resource_id=kb_id
    ):
        raise _not_found("runtime_resource_denied", kb_id=kb_id, document_id=document_id)
    scoped_kb_ids = get_knowledge_bases()
    if scoped_kb_ids is not None and kb_id not in scoped_kb_ids:
        raise _not_found("outside_run_scope", kb_id=kb_id, document_id=document_id)
    db = await get_database()
    if kb_id not in await db.get_knowledge_bases(agent_id):
        raise _not_found("not_assigned", kb_id=kb_id, document_id=document_id)
    kb = next(
        (candidate for candidate in await list_knowledge_bases(kb_ids=[kb_id], limit=1) if candidate.id == kb_id), None
    )
    if kb is None:
        raise _not_found("kb_unavailable", kb_id=kb_id, document_id=document_id)
    if not runtime_principal_can_read_owner(principal, kb.owner_scope) or not can_read_knowledge_base(
        kb, user_id=get_user_id(), is_tenant_admin=get_is_tenant_admin()
    ):
        raise _not_found("not_readable", kb_id=kb_id, document_id=document_id)
    if not runtime_resource_is_enabled(
        principal, resource_type="knowledge_base", resource_name=kb.name, resource_id=kb_id
    ):
        raise _not_found("runtime_resource_denied", kb_id=kb_id, document_id=document_id)

    try:
        reference = await lookup_kb_document_reference(
            kb_id=kb_id,
            document_id=document_id,
            file_path=None,
            source_is_readable=lambda source_id, source_file: runtime_managed_file_is_enabled(
                principal, kb_id=kb_id, document_id=source_id, resource_name=source_file
            ),
        )
    except KBSourceObjectIntegrityError as exc:
        raise _error("SOURCE_INTEGRITY", "KB document source text is unavailable. Reindex the knowledge base.") from exc
    if reference is None:
        raise _not_found("document_missing", kb_id=kb_id, document_id=document_id)
    source_file = reference["source_file"]
    if not runtime_managed_file_is_enabled(
        principal, kb_id=kb_id, document_id=reference["document_id"], resource_name=source_file
    ):
        raise _not_found("runtime_file_denied", kb_id=kb_id, document_id=document_id)
    web_sourced = resolve_document_source_type(reference, default_source_type=kb.source_type) in WEB_SOURCE_TYPES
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

    lines = _source_lines(text)
    if start_line > max(len(lines), 1):
        raise _error(
            "VALIDATION_ERROR", f"start_line {start_line} is past the end; this document has lines 1-{len(lines)}."
        )
    start_index = start_line - 1
    window = lines[start_index : start_index + max_lines] if max_lines else lines[start_index:]
    window_text = "\n".join(window)
    name = source_file if web_sourced else Path(reference.get("file_name") or source_file).name

    def render(page_lines: list[str]) -> str:
        return _render_page(
            name=name,
            kb_id=kb_id,
            document_id=reference["document_id"],
            web_sourced=web_sourced,
            start_line=start_line,
            page_lines=page_lines,
            total_lines=len(lines),
        )

    # The executor's context fit is the history guard for KB pages, so the page is bounded by the cap alone.
    end = largest_fitting_window(window_text, 0, lambda end: window_text[:end], fits=lambda _page: True)
    page_lines = window if end >= len(window_text) else window[: max(1, window_text[:end].count("\n"))]
    return render(page_lines)


__all__ = ["KB_DOCUMENT_NOT_FOUND_MESSAGE", "parse_kb_source", "read_kb_document_page"]
