"""Paged reads of an attachment's text for the model.

Pages are line-addressed and numbered by ``framework.line_pages``; the header names the attachment and its
content trust. Text files (``TEXT_FILE_EXTENSIONS``) are read as their original UTF-8 bytes; uploaded HTML and every
other type are read through their parser.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import sys
from typing import TYPE_CHECKING, Any

from botocore.exceptions import BotoCoreError, ClientError

from agentflow_core.attachment_policy import ATTACHMENT_STATUS_PROCESSING, ATTACHMENT_STATUS_READY
from agentflow_core.attachments.ingestion import get_attachment_content
from agentflow_core.citations.handles import PageCitation
from agentflow_core.citations.read_pages import cited_read_page
from agentflow_core.content_provenance import UNTRUSTED_DOCUMENT, content_trust_header
from agentflow_core.exceptions import ToolError
from agentflow_core.line_pages import render_line_page, select_line_page, split_page_lines
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.storage.s3_service import TenantStorageNotProvisioned, TenantStorageUnavailable, get_s3_service
from agentflow_core.utils.local_ttl_cache import MISSING
from agentflow_core.utils.lru_cache import LruCache
from agentflow_core.utils.startup_slot import StartupSlot
from agentflow_core.utils.text_digest import source_text_sha256

if TYPE_CHECKING:
    from agentflow_core.execution.runtime_context import ToolRuntimeContext

logger = get_logger()

ATTACHMENT_READER_TOOL_NAME = "read_attachment"

# Text formats an agent can author and read back byte-for-byte, with the MIME type each is stored under.
TEXT_FILE_CONTENT_TYPES: dict[str, str] = {
    ".csv": "text/csv",
    ".html": "text/html",
    ".json": "application/json",
    ".md": "text/markdown",
    ".txt": "text/plain",
    ".xml": "application/xml",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
}
TEXT_FILE_EXTENSIONS = frozenset(TEXT_FILE_CONTENT_TYPES)
_TEXT_CACHE_MAX_BYTES = 256 * 1024 * 1024


def _text_cache_entry_bytes(key: tuple[str, ...], text: str) -> int:
    # Account for retained strings and tuple, plus map node/hash-table overhead per entry.
    return sys.getsizeof(text) + sum(sys.getsizeof(part) for part in key) + sys.getsizeof(key) + 128


_TEXT_CACHE: LruCache[tuple[str, ...], str] = LruCache(max_weight=_TEXT_CACHE_MAX_BYTES, weigh=_text_cache_entry_bytes)
_text_cache_override: StartupSlot[LruCache[tuple[str, ...], str]] = StartupSlot(
    missing="No attachment text cache override is installed."
)


def _active_text_cache() -> LruCache[tuple[str, ...], str]:
    override = _text_cache_override.value
    return _TEXT_CACHE if override is None else override


@contextmanager
def use_text_cache_budget_for_testing(max_bytes: int) -> Iterator[None]:
    """Read attachment text through an empty cache that retains at most ``max_bytes``."""
    with _text_cache_override.override(LruCache(max_weight=max_bytes, weigh=_text_cache_entry_bytes)):
        yield


_STORAGE_ERRORS = (BotoCoreError, ClientError, TenantStorageNotProvisioned, TenantStorageUnavailable, TimeoutError)


def _storage_unavailable(tool_name: str) -> ToolError:
    return ToolError(
        message="Attachment storage is temporarily unavailable. Retry shortly.",
        tool_name=tool_name,
        error_type="STORAGE_UNAVAILABLE",
        is_retryable=True,
    )


def _attachment_unavailable(tool_name: str) -> ToolError:
    return ToolError(
        message="This attachment's content is unavailable; the original file cannot be read as text.",
        tool_name=tool_name,
        error_type="ATTACHMENT_UNAVAILABLE",
        is_retryable=False,
    )


def _log_failure(tool_name: str, file_id: str, exc: BaseException) -> None:
    logger.error(
        "Attachment read failed",
        event=f"tool.{tool_name}.failed",
        data={"file_id": file_id, "error_class": type(exc).__name__},
        exc_info=exc,
    )


async def fetch_text_attachment_bytes(metadata: dict[str, Any], *, tenant_id: str, tool_name: str) -> bytes:
    """Download a text attachment's original bytes, mapping object-store failures to typed tool errors."""
    file_id = metadata["file_id"]
    s3_key = metadata["s3_key"]
    if not s3_key:
        raise _attachment_unavailable(tool_name)
    try:
        return await get_s3_service(tenant_id).download_file(s3_key, return_content=True)
    except ClientError as exc:
        _log_failure(tool_name, file_id, exc)
        if exc.response["Error"]["Code"] in {"NoSuchKey", "404"}:
            raise _attachment_unavailable(tool_name) from exc
        raise _storage_unavailable(tool_name) from exc
    except _STORAGE_ERRORS as exc:
        _log_failure(tool_name, file_id, exc)
        raise _storage_unavailable(tool_name) from exc


async def load_attachment_text(metadata: dict[str, Any], *, tenant_id: str, tool_name: str) -> str:
    """Return an attachment's full text: original UTF-8 for text files, parsed text for uploaded HTML and the rest."""
    processing_status = metadata["processing_status"]
    if processing_status == ATTACHMENT_STATUS_PROCESSING:
        raise ToolError(
            message="This attachment is still being processed. Retry shortly.",
            tool_name=tool_name,
            error_type="FILE_PROCESSING",
            is_retryable=True,
        )
    file_type = metadata["file_type"].lower()
    # An uploaded web page reaches the model as its parsed text; HTML written in a chat is read back as written.
    uploaded_html = file_type == ".html" and metadata["source"] is None
    if processing_status != ATTACHMENT_STATUS_READY and (file_type not in TEXT_FILE_EXTENSIONS or uploaded_html):
        raise _attachment_unavailable(tool_name)
    # Only immutable content is cached. Every caller still authorizes the attachment and supplies current
    # processing metadata; status, grants and rows are never cached. Legacy rows acquire a checksum on first read.
    cache_key = (
        (
            tenant_id,
            get_s3_service(tenant_id).bucket_name,
            metadata["s3_key"],
            metadata["content_hash"],
            "source" if file_type in TEXT_FILE_EXTENSIONS and not uploaded_html else "extracted",
        )
        if metadata["content_hash"] is not None
        else None
    )
    if cache_key is not None and (cached := _active_text_cache().get(cache_key)) is not MISSING:
        return cached
    text = await _load_attachment_text(metadata, tenant_id=tenant_id, tool_name=tool_name, uploaded_html=uploaded_html)
    if cache_key is not None:
        _active_text_cache().set(cache_key, text)
    return text


async def _load_attachment_text(
    metadata: dict[str, Any], *, tenant_id: str, tool_name: str, uploaded_html: bool
) -> str:
    file_id = metadata["file_id"]
    if metadata["file_type"].lower() in TEXT_FILE_EXTENSIONS and not uploaded_html:
        content = await fetch_text_attachment_bytes(metadata, tenant_id=tenant_id, tool_name=tool_name)
        return content.decode("utf-8", errors="replace")
    try:
        attachment = await get_attachment_content(file_id, tenant=tenant_id, full=True, metadata=metadata)
    except RuntimeError as exc:
        _log_failure(tool_name, file_id, exc)
        if isinstance(exc.__cause__, _STORAGE_ERRORS):
            raise _storage_unavailable(tool_name) from exc
        raise ToolError(
            message="This attachment's text could not be extracted; the original file remains downloadable.",
            tool_name=tool_name,
            error_type="EXTRACTION_FAILED",
            is_retryable=False,
        ) from exc
    if attachment is None or attachment["metadata"]["processing_status"] != ATTACHMENT_STATUS_READY:
        raise _attachment_unavailable(tool_name)
    return attachment["content"]["text"]


async def read_attachment_page(
    metadata: dict[str, Any],
    *,
    start_line: int,
    max_lines: int,
    tenant_id: str,
    tool_name: str,
    runtime: ToolRuntimeContext | None = None,
) -> str:
    """Render the page of an authorized attachment that starts at ``start_line``."""
    text = await load_attachment_text(metadata, tenant_id=tenant_id, tool_name=tool_name)
    page = select_line_page(
        split_page_lines(text), start_line=start_line, max_lines=max_lines, tool_name=tool_name, noun="attachment"
    )
    header = [
        f"**Attachment:** {metadata['original_name']} ({metadata['file_type']}) · file_id {metadata['file_id']}",
        content_trust_header(UNTRUSTED_DOCUMENT),
    ]
    rendered = render_line_page(header, page)
    if not page.lines or runtime is None or runtime.conversation.conversation_id is None:
        return rendered
    return await cited_read_page(
        rendered,
        PageCitation(
            citation_type="file",
            locator=metadata["file_id"],
            file=metadata["original_name"],
            start_line=page.start_line,
            end_line=page.end_line,
            text_sha256=source_text_sha256(text),
        ),
        runtime=runtime,
    )


__all__ = [
    "ATTACHMENT_READER_TOOL_NAME",
    "TEXT_FILE_CONTENT_TYPES",
    "TEXT_FILE_EXTENSIONS",
    "fetch_text_attachment_bytes",
    "load_attachment_text",
    "read_attachment_page",
]
