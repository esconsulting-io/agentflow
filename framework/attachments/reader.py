"""Paged reads of an attachment's text for the model.

A page is the largest window of the attachment's text, at most ``READ_PAGE_CHARS``, whose rendered result enters
conversation history whole. Its header names the attachment, the characters shown and, when more remains, the
continuation cursor, which is repeated as the last line so a later preview still carries it.

Text files (``TEXT_FILE_EXTENSIONS``) are read as their original UTF-8 bytes; uploaded HTML and every other type are
read through their parser. The cursor is base64url ``{"file_id", "offset"}`` and stays valid across releases.
"""

from __future__ import annotations

import base64
import binascii
import json
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from framework.attachments.ingestion import get_attachment_content
from framework.attachments.policy import ATTACHMENT_STATUS_PROCESSING, ATTACHMENT_STATUS_READY
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.services.s3_service import TenantStorageNotProvisioned, TenantStorageUnavailable, get_s3_service
from framework.tools.result_serialization import READ_PAGE_CHARS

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
UNTRUSTED_DOCUMENT_CONTENT = "untrusted_document"
_STORAGE_ERRORS = (BotoCoreError, ClientError, TenantStorageNotProvisioned, TenantStorageUnavailable, TimeoutError)


def encode_attachment_cursor(file_id: str, offset: int) -> str:
    payload = json.dumps({"file_id": file_id, "offset": offset}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def _invalid_cursor(tool_name: str, message: str) -> ToolError:
    return ToolError(message=message, tool_name=tool_name, error_type="VALIDATION_ERROR", is_retryable=False)


def decode_attachment_cursor(cursor: str, file_id: str, *, tool_name: str) -> int:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise _invalid_cursor(tool_name, "cursor is invalid; pass the Next cursor from the previous page") from None
    if not isinstance(payload, dict) or type(payload.get("offset")) is not int or payload["offset"] < 0:
        raise _invalid_cursor(tool_name, "cursor is invalid; pass the Next cursor from the previous page")
    if payload.get("file_id") != file_id:
        raise _invalid_cursor(tool_name, "cursor belongs to a different attachment; pass it with its own file_id")
    return payload["offset"]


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
        exc_info=True,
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
    file_id = metadata["file_id"]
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
    if file_type in TEXT_FILE_EXTENSIONS and not uploaded_html:
        content = await fetch_text_attachment_bytes(metadata, tenant_id=tenant_id, tool_name=tool_name)
        return content.decode("utf-8", errors="replace")
    if processing_status != ATTACHMENT_STATUS_READY:
        raise _attachment_unavailable(tool_name)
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
    if attachment is None:
        raise _attachment_unavailable(tool_name)
    return attachment["content"]["text"]


def render_attachment_page(*, metadata: dict[str, Any], text: str, offset: int, end: int) -> str:
    file_id = metadata["file_id"]
    lines = [
        f"**Attachment:** {metadata['original_name']} ({metadata['file_type']}) · file_id {file_id}",
        f"**Showing:** chars {offset + 1 if end > offset else offset}-{end} of {len(text)}",
    ]
    next_line = f"**Next cursor:** {encode_attachment_cursor(file_id, end)}" if end < len(text) else None
    if next_line is not None:
        lines.append(next_line)
    lines.extend([f"**Content trust:** {UNTRUSTED_DOCUMENT_CONTENT}", "", "**Content:**", text[offset:end]])
    if next_line is not None:
        lines.extend(["", next_line])
    return "\n".join(lines)


async def read_attachment_page(metadata: dict[str, Any], *, cursor: str, tenant_id: str, tool_name: str) -> str:
    """Render the page of an authorized attachment that starts at ``cursor`` (the first page when empty)."""
    file_id = metadata["file_id"]
    offset = decode_attachment_cursor(cursor, file_id, tool_name=tool_name) if cursor else 0
    text = await load_attachment_text(metadata, tenant_id=tenant_id, tool_name=tool_name)
    if offset > len(text):
        raise _invalid_cursor(tool_name, f"cursor is past the end of this attachment ({len(text)} characters)")
    end = min(len(text), offset + READ_PAGE_CHARS)
    if end < len(text):
        newline = text.rfind("\n", offset + (end - offset) // 2, end)
        if newline >= 0:
            end = newline + 1
    return render_attachment_page(metadata=metadata, text=text, offset=offset, end=end)


__all__ = [
    "ATTACHMENT_READER_TOOL_NAME",
    "TEXT_FILE_CONTENT_TYPES",
    "TEXT_FILE_EXTENSIONS",
    "UNTRUSTED_DOCUMENT_CONTENT",
    "decode_attachment_cursor",
    "encode_attachment_cursor",
    "fetch_text_attachment_bytes",
    "load_attachment_text",
    "read_attachment_page",
    "render_attachment_page",
]
