"""File operation tools for reading, writing, and listing files."""

import base64
import binascii
import contextlib
from datetime import datetime
import glob
import itertools
import json
import mimetypes
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Annotated, Any, Literal, get_args

from fastapi import HTTPException
from pydantic import Field

from config.settings import DEFAULT_AGENT_LLM_MODEL, settings
from framework.artifacts.attachment_formats import WORKSPACE_FILE_SOURCE_TAG
from framework.attachments import (
    fetch_attachment_bytes,
    get_attachment_content,
    get_attachment_metadata,
    ingest_bytes,
    search_attachment_files,
)
from framework.attachments.ingestion import count_attachment_tokens
from framework.attachments.metadata import metadata_conversation_id
from framework.attachments.policy import MAX_ATTACHMENT_CONTEXT_TOKENS, validate_attachment_file_id
from framework.context.tool_context import (
    get_agent_id,
    get_auth_principal,
    get_conversation_id,
    get_is_tenant_admin,
    get_knowledge_bases,
    get_tenant_id,
    get_user_id,
)
from framework.database.connection import get_database
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.execution.scoped_runtime import (
    runtime_managed_file_is_enabled,
    runtime_resource_is_enabled,
)
from framework.knowledge.access_policy import can_read_knowledge_base
from framework.knowledge.citation_locator import build_kb_document_locator, parse_kb_document_locator
from framework.knowledge.kb_document_lookup import lookup_kb_document_reference
from framework.knowledge.kb_lookup import list_knowledge_bases as list_registered_knowledge_bases
from framework.knowledge.kb_source_objects import (
    KBSourceObjectIntegrityError,
    KBSourceObjectStoreError,
    KBSourceObjectTooLargeError,
    read_kb_source_object,
)
from framework.knowledge.scope_policy import runtime_principal_can_read_knowledge_base
from framework.knowledge.source_text import SourceTextReference
from framework.logging.enhanced_logger import get_logger
from framework.services.access_control_service import require_conversation_access
from framework.services.s3_service import get_s3_service
from framework.utils.timeout_utils import run_with_timeout
from framework.utils.validation import validate_integer_range

logger = get_logger()

DirectoryPattern = Literal[
    "*",
    "*.txt",
    "*.csv",
    "*.json",
    "*.md",
    "*.yaml",
    "*.yml",
    "*.html",
    "*.xml",
    "*.pdf",
    "*.docx",
    "*.xlsx",
]

# UUID pattern for detecting query result file UUIDs
UUID_PATTERN = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
# `kb://<kb_id>/<percent-encoded-document_id>` URI for KB source-document reads.
QUERY_RESULTS_DIR = Path("query_results")
# Tools that read an uploaded attachment's content and a knowledge-base source document. Other tools name these
# readers in model-facing guidance through these constants, so a reader rename changes every reference at once.
ATTACHMENT_READER_TOOL_NAME = "read_file"
KB_DOCUMENT_READER_TOOL_NAME = "read_kb_document"
TOOL_WORKSPACE_BASE = Path(
    os.getenv("AGENTFLOW_TOOL_WORKSPACE_ROOT", str(Path(tempfile.gettempdir()) / "agentflow-tool-workspaces"))
).resolve()
MAX_FILE_READ_CHARS = int(os.getenv("AGENTFLOW_FILE_TOOL_MAX_READ_CHARS", "262144"))
RAW_TEXT_ATTACHMENT_TYPES = frozenset({".txt", ".md", ".csv", ".json", ".html"})
MAX_KB_DOCUMENT_READ_CHARS = settings.AGENTFLOW_FILE_TOOL_MAX_KB_DOCUMENT_CHARS
MAX_FILE_WRITE_CHARS = int(os.getenv("AGENTFLOW_FILE_TOOL_MAX_WRITE_CHARS", "262144"))
MAX_FILE_PATH_CHARS = 512
MAX_KB_SOURCE_URI_CHARS = 4096
MAX_FILE_MAX_LINES = 10000
MAX_KB_DOCUMENT_BYTES = settings.AGENTFLOW_FILE_TOOL_MAX_KB_DOCUMENT_BYTES
MAX_KB_DOCUMENT_LINE_CHARS = 1024
MAX_FILE_START_LINE = 2_147_483_647
MAX_DIRECTORY_ENTRIES = int(os.getenv("AGENTFLOW_FILE_TOOL_MAX_DIRECTORY_ENTRIES", "200"))
MAX_ATTACHMENT_SEARCH_CHARS = 200
MAX_ATTACHMENT_CONVERSATION_ID_CHARS = 256
MAX_ATTACHMENT_FILE_ID_CHARS = 36
MAX_ATTACHMENT_SEARCH_LIMIT = 50
ALLOWED_FILE_EXTENSIONS = frozenset(
    ext.strip().lower()
    for ext in os.getenv(
        "AGENTFLOW_FILE_TOOL_ALLOWED_EXTENSIONS",
        ".csv,.html,.json,.md,.txt,.xml,.yaml,.yml",
    ).split(",")
    if ext.strip()
)
DISALLOWED_PATH_PARTS = {"..", ".env", ".git", "__pycache__"}
ALLOWED_DIRECTORY_PATTERNS = get_args(DirectoryPattern)

FileToolPath = Annotated[str, Field(min_length=1, max_length=MAX_FILE_PATH_CHARS)]
KBSourceURI = Annotated[str, Field(min_length=1, max_length=MAX_KB_SOURCE_URI_CHARS)]
FileToolContent = Annotated[str, Field(max_length=MAX_FILE_WRITE_CHARS)]
FileToolMaxLines = Annotated[int, Field(ge=0, le=MAX_FILE_MAX_LINES)]
FileToolStartLine = Annotated[int, Field(ge=1, le=MAX_FILE_START_LINE)]
FileToolCursor = Annotated[str, Field(max_length=512)]
AttachmentSearchText = Annotated[str, Field(max_length=MAX_ATTACHMENT_SEARCH_CHARS)]
AttachmentConversationId = Annotated[str, Field(max_length=MAX_ATTACHMENT_CONVERSATION_ID_CHARS)]
AttachmentFileId = Annotated[str, Field(max_length=MAX_ATTACHMENT_FILE_ID_CHARS)]
AttachmentSearchLimit = Annotated[int, Field(ge=1, le=MAX_ATTACHMENT_SEARCH_LIMIT)]


def _validate_text_field(
    value: Any,
    *,
    field_name: str,
    tool_name: str,
    max_chars: int,
    required: bool = False,
    preserve_whitespace: bool = False,
    reject_surrounding_whitespace: bool = False,
) -> str:
    if not isinstance(value, str):
        raise ToolError(tool_name=tool_name, message=f"{field_name} must be a string")
    if reject_surrounding_whitespace and value != value.strip():
        raise ToolError(tool_name=tool_name, message=f"{field_name} must not have surrounding whitespace")
    validated = value if preserve_whitespace or reject_surrounding_whitespace else value.strip()
    if required and not validated.strip():
        raise ToolError(tool_name=tool_name, message=f"{field_name} is required")
    if len(validated) > max_chars:
        raise ToolError(tool_name=tool_name, message=f"{field_name} cannot exceed {max_chars} characters")
    return validated


def _validate_directory_pattern(value: Any) -> DirectoryPattern:
    if value not in ALLOWED_DIRECTORY_PATTERNS:
        choices = ", ".join(ALLOWED_DIRECTORY_PATTERNS)
        raise ToolError(tool_name="list_directory", message=f"pattern must be one of: {choices}")
    return value


def _ensure_private_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        path.chmod(stat.S_IRWXU)


def _ensure_private_file(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def _safe_workspace_segment(value: str | None, label: str) -> str:
    if not value or not value.strip():
        raise ValueError(f"{label} context is required for file workspace access")
    segment = re.sub(r"[^A-Za-z0-9_.-]+", "_", value.strip())[:128].strip(".")
    if not segment:
        raise ValueError(f"{label} context is invalid for file workspace access")
    return segment


def _workspace_root() -> Path:
    """Return the current tenant/user isolated file-tool workspace."""
    tenant = _safe_workspace_segment(get_tenant_id(), "Tenant")
    user = _safe_workspace_segment(get_user_id(), "User")
    root = (TOOL_WORKSPACE_BASE / tenant / user).resolve()
    _ensure_private_directory(root)
    return root


def _attachment_not_found_message(file_id: str) -> str:
    return (
        f"Attachment not found for UUID '{file_id}'. "
        "Use the exact file_id returned by an available attachment search result. "
        "Do not invent UUIDs or pass entity/record IDs as paths. "
        "For KB use kb://<kb_id>/<document_id>; for workspace use a relative path."
    )


def _attachment_access_denied_error(file_id: str, *, tool_name: str) -> ToolError:
    return ToolError(
        tool_name=tool_name,
        message=f"Attachment access denied for UUID '{file_id}'.",
        error_type="ACCESS_DENIED",
        is_retryable=False,
    )


def _encode_attachment_cursor(file_id: str, offset: int) -> str:
    payload = json.dumps({"file_id": file_id, "offset": offset}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def _decode_attachment_cursor(cursor: str, file_id: str) -> int:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
    except (binascii.Error, ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
        raise ToolError(
            tool_name="read_file",
            message="cursor is invalid; use the continuation cursor returned by read_file",
            error_type="VALIDATION_ERROR",
            is_retryable=False,
        ) from None
    if not isinstance(payload, dict) or type(payload.get("offset")) is not int or payload["offset"] < 0:
        raise ToolError(
            tool_name="read_file",
            message="cursor is invalid; use the continuation cursor returned by read_file",
            error_type="VALIDATION_ERROR",
            is_retryable=False,
        )
    if payload.get("file_id") != file_id:
        raise ToolError(
            tool_name="read_file",
            message="cursor does not belong to this attachment",
            error_type="VALIDATION_ERROR",
            is_retryable=False,
        )
    return payload["offset"]


def _render_attachment_read(
    *,
    metadata: dict[str, Any],
    file_id: str,
    content: dict[str, Any],
    content_text: str,
    next_offset: int,
    total_length: int,
) -> str:
    result_parts = [
        f"**Uploaded File:** {metadata['original_name']} ({metadata['file_type']})",
        f"**UUID:** {file_id}",
        f"**Size:** {metadata['file_size']:,} bytes",
        f"**Uploaded:** {metadata['uploaded_at'][:19].replace('T', ' ')}",
        f"**Summary:** {content.get('summary') or metadata.get('summary') or ''}",
        "",
        "**Content:**",
        content_text,
    ]
    if next_offset < total_length:
        result_parts.append(
            f"... [more content available: call read_file with cursor="
            f"{_encode_attachment_cursor(file_id, next_offset)}] ..."
        )
    return "\n".join(result_parts)


_KB_DOCUMENT_NOT_FOUND_MESSAGE = (
    "KB document not found. "
    "Use the exact source URI returned by an available knowledge-base search result and pass it unchanged. "
    "Do not construct document IDs from slugs or filenames."
)


_WORKSPACE_FILE_NOT_FOUND_MESSAGE = (
    "Workspace file not found. "
    "Use the exact relative path returned when the file was created or listed. "
    "For attachments or KB documents, use the exact identifier returned by an available search result."
)


def _not_found_error(*, tool_name: str, message: str) -> ToolError:
    return ToolError(
        tool_name=tool_name,
        message=message,
        error_type="NOT_FOUND",
        is_retryable=False,
    )


async def _require_attachment_read_access(metadata: dict, *, file_id: str, tool_name: str) -> None:
    """Authorize attachment reads using request-scoped tenant/user context."""
    if get_is_tenant_admin():
        return

    user_id = get_user_id()
    conversation_id = metadata_conversation_id(metadata)
    if conversation_id:
        if not user_id:
            raise _attachment_access_denied_error(file_id, tool_name=tool_name)
        try:
            await require_conversation_access(conversation_id, user_id)
        except HTTPException as exc:
            if exc.status_code in {401, 403, 404}:
                raise _attachment_access_denied_error(file_id, tool_name=tool_name) from exc
            raise
        return

    if user_id and metadata.get("uploaded_by_user_id") == user_id:
        return

    raise _attachment_access_denied_error(file_id, tool_name=tool_name)


def _validate_workspace_file_path(candidate: Path, *, original_path: str, require_extension: bool) -> None:
    if any(part != "." and (part in DISALLOWED_PATH_PARTS or part.startswith(".")) for part in candidate.parts):
        raise ValueError("Hidden, environment, and internal paths are not allowed")
    suffix = candidate.suffix
    if require_extension:
        # File operations (``read_file``, ``write_file``, ``edit_file``) require a known
        # extension so extensionless filenames like ``Makefile``,
        # ``credentials``, or ``script`` can't slip past the allowlist.
        # Directory operations (``list_directory(".")``) opt out via the
        # ``require_extension=False`` path below.
        if not suffix or suffix.lower() not in ALLOWED_FILE_EXTENSIONS:
            allowed = ", ".join(sorted(ALLOWED_FILE_EXTENSIONS))
            label = suffix or "<none>"
            raise ValueError(f"File extension '{label}' is not allowed. Allowed extensions: {allowed}")
    elif suffix and suffix.lower() not in ALLOWED_FILE_EXTENSIONS:
        # Directory paths can be extensionless, but if a suffix IS present
        # we still enforce the allowlist to keep ``list_directory("a.exe")``
        # from passing pre-resolution.
        allowed = ", ".join(sorted(ALLOWED_FILE_EXTENSIONS))
        raise ValueError(f"File extension '{suffix}' is not allowed. Allowed extensions: {allowed}")
    if len(original_path.encode("utf-8")) > MAX_FILE_PATH_CHARS:
        raise ValueError("Path is too long")


async def _read_kb_document(
    kb_id: str,
    document_id: str,
    max_lines: int = 0,
    start_line: int = 1,
    *,
    tool_name: str = "read_file",
) -> str:
    """Fetch a KB source document by `kb://<kb_id>/<document_id>` and return its decoded text.

    Authorization mirrors the retrieval tool's KB resolution and the
    ``app.endpoints.document_viewer`` endpoint: the KB must be inside the signed
    runtime entitlement, the calling agent must have ``kb_id`` in its
    ``agent_knowledge_bases`` assignments, and the requesting user must satisfy
    ``can_read_knowledge_base``. Refusals return the same "KB document not found"
    wording as a genuinely missing document so the LLM can't distinguish
    unauthorized from missing.
    """
    agent_id = get_agent_id()
    if not agent_id:
        raise ToolError(tool_name=tool_name, message="Agent context required for KB document access")

    principal = get_auth_principal()
    if not runtime_resource_is_enabled(
        principal,
        resource_type="knowledge_base",
        resource_name=kb_id,
        resource_id=kb_id,
    ):
        raise _not_found_error(tool_name=tool_name, message=_KB_DOCUMENT_NOT_FOUND_MESSAGE)

    scoped_kb_ids = get_knowledge_bases()
    if scoped_kb_ids is not None and kb_id not in scoped_kb_ids:
        raise _not_found_error(tool_name=tool_name, message=_KB_DOCUMENT_NOT_FOUND_MESSAGE)

    db = await get_database()
    assigned_kb_ids = await db.get_knowledge_bases(agent_id)
    if kb_id not in assigned_kb_ids:
        raise _not_found_error(tool_name=tool_name, message=_KB_DOCUMENT_NOT_FOUND_MESSAGE)
    matching_kbs = await list_registered_knowledge_bases(kb_ids=[kb_id], limit=1)
    kb = next((candidate for candidate in matching_kbs if candidate.id == kb_id), None)
    if kb is None:
        raise _not_found_error(tool_name=tool_name, message=_KB_DOCUMENT_NOT_FOUND_MESSAGE)
    if not runtime_principal_can_read_knowledge_base(principal, kb_id, getattr(kb, "owner_scope", None)):
        raise _not_found_error(tool_name=tool_name, message=_KB_DOCUMENT_NOT_FOUND_MESSAGE)
    if not can_read_knowledge_base(
        kb,
        user_id=get_user_id(),
        is_tenant_admin=get_is_tenant_admin(),
    ):
        raise _not_found_error(tool_name=tool_name, message=_KB_DOCUMENT_NOT_FOUND_MESSAGE)

    try:
        reference = await lookup_kb_document_reference(
            kb_id=kb_id,
            document_id=document_id,
            file_path=None,
            source_is_readable=lambda source_id, source_file: runtime_managed_file_is_enabled(
                principal,
                kb_id=kb_id,
                document_id=source_id,
                resource_name=source_file,
            ),
        )
    except KBSourceObjectIntegrityError as exc:
        raise ToolError(
            tool_name=tool_name,
            message="KB document source text is unavailable. Reindex the knowledge base.",
        ) from exc
    if reference is None:
        raise _not_found_error(tool_name=tool_name, message=_KB_DOCUMENT_NOT_FOUND_MESSAGE)
    tenant = get_tenant_id()
    if not tenant:
        raise ToolError(tool_name=tool_name, message="Tenant context required for KB document access")
    source_text = (
        SourceTextReference.model_validate_json(reference["source_text"]) if "source_text" in reference else None
    )
    try:
        source_object = await read_kb_source_object(
            tenant_id=tenant,
            kb_id=kb_id,
            document_id=document_id,
            s3_key=source_text.object_key if source_text is not None else reference.get("s3_key"),
            max_bytes=MAX_KB_DOCUMENT_BYTES,
            expected_size_bytes=source_text.size_bytes if source_text is not None else None,
            expected_checksum_sha256=source_text.checksum_sha256 if source_text is not None else None,
            s3_service_factory=get_s3_service,
        )
    except KBSourceObjectTooLargeError as exc:
        raise ToolError(
            tool_name=tool_name,
            message=(
                f"KB document is too large to read directly ({exc.size:,} bytes). "
                "Use retrieval/search snippets instead."
            ),
        ) from exc
    except KBSourceObjectIntegrityError as exc:
        logger.error(
            "KB document source object integrity failure",
            event="file.read.kb_source_integrity_failed",
            data={"kb_id": kb_id, "document_id": document_id, "reason": exc.reason},
        )
        raise ToolError(
            tool_name=tool_name,
            message="KB document source is unavailable. Refresh or re-ingest the knowledge base.",
        ) from exc
    except KBSourceObjectStoreError as exc:
        logger.error(
            "KB document source object store unavailable",
            event="file.read.kb_source_store_unavailable",
            data={"kb_id": kb_id, "document_id": document_id},
        )
        raise ToolError(
            tool_name=tool_name,
            message="KB document storage is temporarily unavailable. Try again later.",
        ) from exc
    content_bytes = source_object.content
    source_name = str(reference["file_path"] or source_object.key)
    from framework.knowledge.sources.file import extract_file_bytes

    try:
        text = (
            content_bytes.decode("utf-8")
            if source_text is not None
            else await extract_file_bytes(content_bytes, source_name=source_name)
        )
    except UnicodeDecodeError:
        raise ToolError(tool_name=tool_name, message="KB document is not UTF-8 text") from None
    except Exception as exc:  # noqa: BLE001 - normalize parser-specific failures at the tool boundary
        suffix = Path(source_name).suffix.lower() or "unknown"
        raise ToolError(
            tool_name=tool_name,
            message=f"KB document text extraction failed for {suffix} source",
        ) from exc

    source_lines = [
        line_part
        for line in text.splitlines()
        for line_part in (
            [line]
            if len(line) <= MAX_KB_DOCUMENT_LINE_CHARS
            else [
                line[offset : offset + MAX_KB_DOCUMENT_LINE_CHARS]
                for offset in range(0, len(line), MAX_KB_DOCUMENT_LINE_CHARS)
            ]
        )
    ]
    start_index = start_line - 1
    if start_index >= len(source_lines) and source_lines:
        raise ToolError(
            tool_name=tool_name,
            message=f"start_line {start_line} is beyond the document's {len(source_lines)} extracted lines",
        )
    requested_end_index = len(source_lines) if max_lines == 0 else min(len(source_lines), start_index + max_lines)
    page_lines: list[str] = []
    page_chars = 0
    end_index = start_index
    while end_index < requested_end_index:
        line = source_lines[end_index]
        added_chars = len(line) + bool(page_lines)
        if page_lines and page_chars + added_chars > MAX_KB_DOCUMENT_READ_CHARS:
            break
        page_lines.append(line)
        page_chars += added_chars
        end_index += 1
    text = "\n".join(page_lines)
    has_more_lines = end_index < len(source_lines)
    truncated = end_index < requested_end_index

    header_lines = [
        f"**Knowledge Base Document:** {reference['file_path']}",
        f"**KB ID:** {kb_id}",
        f"**Document ID:** {reference['document_id']}",
        f"**{'Extracted text size' if source_text is not None else 'Size'}:** {len(content_bytes):,} bytes",
        f"**Lines:** {start_line}-{end_index} of {len(source_lines)}",
    ]
    if page_lines:
        citation = {
            "type": "kb_document",
            "url": build_kb_document_locator(kb_id, reference["document_id"]),
            "file": reference.get("file_name") or Path(reference["file_path"]).name,
            "kb_name": kb.name,
            "start_line": str(start_line),
            "end_line": str(end_index),
        }
        header_lines.append(f"**Citation:** {json.dumps(citation, ensure_ascii=False)}")
    header_lines.extend(["", "**Content:**", text])
    if truncated:
        header_lines.append(f"... [content truncated to first {MAX_KB_DOCUMENT_READ_CHARS} chars] ...")
    if has_more_lines:
        header_lines.append(f"... [more content available: call again with start_line={end_index + 1}] ...")
    return "\n".join(header_lines)


def _resolve_workspace_path(path: str, *, allow_missing: bool = False, expect_file: bool = True) -> Path:
    """Resolve a path and ensure it stays inside the tool workspace root.

    ``expect_file=True`` (the default, used by ``read_file`` / ``write_file``)
    requires the path to carry one of ``ALLOWED_FILE_EXTENSIONS``. Set
    ``expect_file=False`` for directory operations like ``list_directory``
    where the input may be ``.`` or another extensionless segment.
    """
    if not isinstance(path, str) or not path.strip():
        raise ValueError("Path is required")

    if path != path.strip():
        raise ValueError("Path must not have surrounding whitespace")

    raw_path = path
    candidate = Path(raw_path)
    if candidate.is_absolute() or "~" in candidate.parts:
        raise ValueError("File tool paths must be relative to the tenant workspace")

    root = _workspace_root()
    resolved = (root / candidate).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError("Path is outside the tenant workspace") from exc

    _validate_workspace_file_path(candidate, original_path=raw_path, require_extension=expect_file)

    if not allow_missing and not resolved.exists():
        raise FileNotFoundError(f"Path not found: {path}")

    return resolved


@tool(
    name=KB_DOCUMENT_READER_TOOL_NAME,
    label="Read Knowledge Base Document",
    description=(
        "Read source text from an assigned knowledge base using only a "
        "kb://<kb_id>/<document_id> URI copied unchanged from retrieval or the KB catalog's `source` field. "
        "Never construct document IDs from filenames or slugs. "
        "Large sources are automatically truncated to the model's available context; use max_lines and start_line "
        "for smaller sequential reads. "
        "Verify the requested file's identity; a matching title does not prove originality. "
        "Copy the returned Citation unchanged, including its line bounds; "
        "never invent a chunk ID or line range. "
        "Continue reading when the returned lines do not establish the requested fact. "
        "This tool cannot read workspace files, attachments, or query results."
    ),
    tags=["read", "kb", "knowledge_base"],
    group="Agent Capabilities",
    icon="database",
    evictable=True,
)
async def read_kb_document(
    source: KBSourceURI,
    max_lines: FileToolMaxLines = 0,
    start_line: FileToolStartLine = 1,
) -> str:
    """Read only an assigned KB source document; reject every other path kind."""
    source = _validate_text_field(
        source,
        field_name="source",
        tool_name="read_kb_document",
        max_chars=MAX_KB_SOURCE_URI_CHARS,
        required=True,
        reject_surrounding_whitespace=True,
    )
    max_lines = validate_integer_range(
        max_lines,
        field_name="max_lines",
        tool_name="read_kb_document",
        minimum=0,
        maximum=MAX_FILE_MAX_LINES,
    )
    start_line = validate_integer_range(
        start_line,
        field_name="start_line",
        tool_name="read_kb_document",
        minimum=1,
        maximum=MAX_FILE_START_LINE,
    )
    try:
        kb_id, document_id = parse_kb_document_locator(source)
    except ValueError:
        raise ToolError(
            tool_name="read_kb_document",
            message="source must be a kb://<kb_id>/<document_id> URI",
        ) from None
    return await _read_kb_document(
        kb_id,
        document_id,
        max_lines=max_lines,
        start_line=start_line,
        tool_name="read_kb_document",
    )


@tool(
    name=ATTACHMENT_READER_TOOL_NAME,
    label="Read File",
    description=(
        "Read file contents using a `kb://<kb_id>/<document_id>` URI, an attachment UUID, "
        "an SQL query result UUID, or a workspace file path. For uploaded attachments use the "
        "UUID (shown in document headers like 'UUID: abc-123-def'), NOT the filename; use the UUID from an "
        "attachment search result or document header, and never invent entity UUIDs or filenames. For KB source "
        "documents, copy the `source` field returned by a knowledge-base search result verbatim. "
        "Large KB sources are automatically truncated to the model's available context; use max_lines and start_line "
        "for smaller sequential reads. For large attachments, use the continuation cursor returned by this tool."
    ),
    tags=["file", "filesystem", "read", "uuid", "attachment", "kb", "knowledge_base"],
    group="File Operations",
    icon="aws_s3",
    evictable=True,
)
async def read_file(
    path: FileToolPath,
    max_lines: FileToolMaxLines = 0,
    start_line: FileToolStartLine = 1,
    cursor: FileToolCursor = "",
) -> str:
    """Read a file from disk, an attachment, an SQL query result, or a KB source document.

    IMPORTANT: For uploaded attachments, always use the UUID identifier, not the filename.
    The UUID is shown in document headers like "Document 1: filename.txt (UUID: abc-123-def)".

    Args:
        path: `kb://<kb_id>/<document_id>` URI for a KB source document,
            UUID of an uploaded attachment or saved SQL query result,
            or a workspace file path.
        max_lines: Maximum number of lines to read (0 means read entire file).
        start_line: First extracted line for a KB source document (1-based).
        cursor: Continuation cursor returned for a large attachment read.

    Returns:
        File contents as string

    Examples:
        # KB source document (use the `source` field from retrieval chunks)
        read_file("kb://550e8400-e29b-41d4-a716-446655440000/doc-42")

        # Uploaded attachment UUID (PREFERRED for attachments)
        read_file("b2ecd2c6-3039-4110-bf52-b623a8bf8bd4")

        # SQL query result UUID
        read_file("550e8400-e29b-41d4-a716-446655440000")
    """
    try:
        path = _validate_text_field(
            path,
            field_name="path",
            tool_name="read_file",
            max_chars=MAX_FILE_PATH_CHARS,
            required=True,
            reject_surrounding_whitespace=True,
        )
        max_lines = validate_integer_range(
            max_lines,
            field_name="max_lines",
            tool_name="read_file",
            minimum=0,
            maximum=MAX_FILE_MAX_LINES,
        )
        start_line = validate_integer_range(
            start_line,
            field_name="start_line",
            tool_name="read_file",
            minimum=1,
            maximum=MAX_FILE_START_LINE,
        )
        cursor = _validate_text_field(
            cursor,
            field_name="cursor",
            tool_name="read_file",
            max_chars=512,
            reject_surrounding_whitespace=True,
        )
        if path.startswith("kb://"):
            try:
                kb_id, doc_id = parse_kb_document_locator(path)
            except ValueError:
                raise ToolError(
                    tool_name="read_file",
                    message="kb:// URI must be 'kb://<kb_id>/<document_id>'",
                ) from None
            return await _read_kb_document(kb_id, doc_id, max_lines=max_lines, start_line=start_line)

        if start_line != 1:
            raise ToolError(tool_name="read_file", message="start_line is supported only for kb:// source documents")

        # Check if path looks like a UUID
        if UUID_PATTERN.match(path):
            # First resolve query result UUIDs deterministically.
            query_results_path = _workspace_root() / QUERY_RESULTS_DIR
            json_file = query_results_path / f"{path}.json"
            csv_file = query_results_path / f"{path}.csv"

            if json_file.exists():
                file_path = json_file
                file_type = "JSON query result"
            elif csv_file.exists():
                file_path = csv_file
                file_type = "CSV query result"
            else:
                # If not a query result UUID, treat as attachment UUID.
                try:
                    validate_attachment_file_id(path)
                except ValueError as exc:
                    raise ToolError(
                        tool_name="read_file",
                        message="Attachment path must be a canonical UUID",
                        error_type="VALIDATION_ERROR",
                        is_retryable=False,
                    ) from exc
                tenant_id = get_tenant_id()
                if not tenant_id:
                    raise ToolError(
                        tool_name="read_file",
                        message="Tenant context is required to read an attachment UUID",
                    )

                metadata = await get_attachment_metadata(path, tenant=tenant_id)
                if not metadata:
                    raise _not_found_error(
                        tool_name="read_file",
                        message=_attachment_not_found_message(path),
                    )
                await _require_attachment_read_access(metadata, file_id=path, tool_name="read_file")
                processing_status = metadata.get("processing_status") or (
                    "processing" if metadata.get("processing", False) else "ready"
                )
                if processing_status == "processing":
                    raise ToolError(
                        tool_name="read_file",
                        message=(
                            f"Attachment '{path}' is still processing. Retry read_file shortly; "
                            "the original remains available once processing completes."
                        ),
                        error_type="FILE_PROCESSING",
                        is_retryable=True,
                    )
                if processing_status != "ready":
                    if str(metadata.get("file_type") or "").lower() not in RAW_TEXT_ATTACHMENT_TYPES:
                        raise ToolError(
                            tool_name="read_file",
                            message=(
                                metadata.get("processing_error")
                                or f"Attachment '{path}' content is unavailable; the original remains downloadable."
                            ),
                            error_type="ATTACHMENT_UNAVAILABLE",
                            is_retryable=False,
                        )
                    try:
                        raw_bytes = await fetch_attachment_bytes(path, tenant=tenant_id)
                        full_text = raw_bytes.decode("utf-8", errors="replace")
                    except Exception as exc:  # noqa: BLE001 - preserve the attachment error contract
                        raise ToolError(
                            tool_name="read_file",
                            message=(
                                f"Attachment '{path}' text could not be read from the original; "
                                "the original remains downloadable."
                            ),
                            error_type="ATTACHMENT_UNAVAILABLE",
                            is_retryable=False,
                        ) from exc
                    content = {
                        "text": full_text,
                        "summary": metadata.get("processing_error") or "Original attachment text",
                    }
                offset = _decode_attachment_cursor(cursor, path) if cursor else 0
                if processing_status == "ready":
                    file_content = await get_attachment_content(path, tenant=tenant_id, full=True, metadata=metadata)
                    if not file_content:
                        raise _not_found_error(
                            tool_name="read_file",
                            message=_attachment_not_found_message(path),
                        )
                    content = file_content["content"]
                    full_text = str(content.get("text") or "")
                if offset > len(full_text):
                    raise ToolError(
                        tool_name="read_file",
                        message="cursor is past the end of this attachment",
                        error_type="VALIDATION_ERROR",
                        is_retryable=False,
                    )
                read_chars = MAX_FILE_READ_CHARS
                content_text = full_text[offset : offset + read_chars]
                if max_lines > 0:
                    content_lines = content_text.splitlines(keepends=True)
                    if len(content_lines) > max_lines:
                        # Advance from the content actually returned. A
                        # cursor must never skip lines hidden by max_lines.
                        content_text = "".join(content_lines[:max_lines])

                def render_bounded(content_length: int) -> str:
                    return _render_attachment_read(
                        metadata=metadata,
                        file_id=path,
                        content=content,
                        content_text=content_text[:content_length],
                        next_offset=offset + content_length,
                        total_length=len(full_text),
                    )

                try:
                    full_content = render_bounded(len(content_text))
                    if (
                        await count_attachment_tokens(full_content, model=DEFAULT_AGENT_LLM_MODEL)
                        > MAX_ATTACHMENT_CONTEXT_TOKENS
                    ):
                        low, high = 0, len(content_text)
                        while low < high:
                            middle = (low + high + 1) // 2
                            candidate = render_bounded(middle)
                            if (
                                await count_attachment_tokens(candidate, model=DEFAULT_AGENT_LLM_MODEL)
                                <= MAX_ATTACHMENT_CONTEXT_TOKENS
                            ):
                                low = middle
                            else:
                                high = middle - 1
                        full_content = render_bounded(low)
                        if (
                            await count_attachment_tokens(full_content, model=DEFAULT_AGENT_LLM_MODEL)
                            > MAX_ATTACHMENT_CONTEXT_TOKENS
                        ):
                            raise ToolError(
                                tool_name="read_file",
                                message="Attachment metadata exceeds the available context budget",
                                error_type="CONTEXT_BUDGET_UNAVAILABLE",
                                is_retryable=False,
                            )
                except ToolError:
                    raise
                except Exception as exc:  # noqa: BLE001 - surface budget enforcement failures
                    logger.error("Could not enforce attachment read context limit", exc_info=True)
                    raise ToolError(
                        tool_name="read_file",
                        message="Unable to enforce the attachment context limit; try again later",
                        error_type="CONTEXT_BUDGET_UNAVAILABLE",
                        is_retryable=True,
                    ) from exc

                logger.info("Read uploaded attachment", event="file.read.uploaded_attachment")
                return full_content

            logger.info("Reading query result file", event="file.read.query_result")
        else:
            # Regular file path
            try:
                file_path = _resolve_workspace_path(path)
            except FileNotFoundError:
                raise _not_found_error(
                    tool_name="read_file",
                    message=_WORKSPACE_FILE_NOT_FOUND_MESSAGE,
                ) from None
            except ValueError:
                raise ToolError(
                    tool_name="read_file",
                    message="File path is invalid; use a relative workspace path",
                    error_type="VALIDATION_ERROR",
                    is_retryable=False,
                ) from None
            file_type = "regular file"

        if not file_path.exists():
            raise _not_found_error(
                tool_name="read_file",
                message=_WORKSPACE_FILE_NOT_FOUND_MESSAGE,
            )
        if not file_path.is_file():
            raise ToolError(tool_name="read_file", message="Workspace path is not a file")

        def read_sync():
            with open(file_path, encoding="utf-8", errors="replace") as f:
                if max_lines > 0:
                    # Read first max_lines if present; if file has long/no-newline lines, cap characters
                    lines = []
                    for i, line in enumerate(f):
                        if i >= max_lines:
                            break
                        lines.append(line)
                    content = "".join(lines)
                    if len(content) == 0:
                        raise ValueError(
                            f"File '{path}' appears to be a single line exceeding {max_lines} lines. "
                            "Cannot read such large files. Consider processing the file in chunks."
                        )
                    # Always cap limited reads to a reasonable size to ensure it's shorter
                    if len(content) > MAX_FILE_READ_CHARS:
                        content = content[:MAX_FILE_READ_CHARS]
                    return content
                else:
                    content = f.read(MAX_FILE_READ_CHARS + 1)
                    if len(content) > MAX_FILE_READ_CHARS:
                        content = content[:MAX_FILE_READ_CHARS]
                        content += f"... [truncated to first {MAX_FILE_READ_CHARS} chars] ..."
                    return content

        content = await run_with_timeout(
            read_sync,
            timeout_type="file_operations",
            wrap_errors=False,
        )

        # Add helpful header for query result files
        if UUID_PATTERN.match(path):
            file_size = file_path.stat().st_size
            header = f"**Query Result File ({file_type})**\n"
            header += f"**UUID:** {path}\n"
            header += f"**Size:** {file_size:,} bytes\n"
            header += f"**Path:** {path}\n\n"
            header += "**Content:**\n"
            content = header + content

        logger.info(
            "Read file",
            event="file.read.completed",
            data={"character_count": len(content), "file_type": file_type},
        )
        return content
    except ToolError:
        raise
    except Exception as exc:
        logger.error("Error reading file", event="file.read.failed", exc_info=True)
        raise ToolError(tool_name="read_file", message="Unable to read file") from exc


@tool(
    name="list_directory",
    label="List Directory",
    description=(
        "List files and directories in a filesystem path with detailed metadata "
        "(size, date, type). For uploaded attachments, use search_attachments instead."
    ),
    tags=["file", "filesystem", "list", "directory", "browse"],
    group="File Operations",
    icon="folder",
)
async def list_directory(
    directory: FileToolPath,
    pattern: DirectoryPattern = "*",
    show_details: bool = True,
) -> str:
    """List files in a filesystem directory with detailed metadata.

    Args:
        directory: Path to the directory to list
        pattern: File pattern to match (default: "*" for all files)
        show_details: Include file size, date, and type information (default: True)

    Returns:
        List of files and directories with metadata as formatted string

    Examples:
        # List current directory with details
        list_directory(".")

        # List a workspace subdirectory
        list_directory("documents")

        # Filter for specific file types
        list_directory(".", "*.csv")

    Note: For uploaded attachments, use search_attachments instead.
    """
    try:
        directory = _validate_text_field(
            directory,
            field_name="directory",
            tool_name="list_directory",
            max_chars=MAX_FILE_PATH_CHARS,
            required=True,
            reject_surrounding_whitespace=True,
        )
        pattern = _validate_directory_pattern(pattern)
        if not isinstance(show_details, bool):
            raise ToolError(tool_name="list_directory", message="show_details must be true or false")
        # Check if directory parameter is a UUID (attachment ID)
        if UUID_PATTERN.match(directory):
            raise ToolError(
                tool_name="list_directory",
                message="Directory listing is not supported for attachment UUIDs. Use search_attachments or read_file.",
            )

        workspace_root = _workspace_root()
        dir_path = _resolve_workspace_path(directory, expect_file=False)

        if not dir_path.exists():
            raise ToolError(tool_name="list_directory", message=f"Directory not found at {directory}")
        if not dir_path.is_dir():
            raise ToolError(tool_name="list_directory", message=f"{directory} is not a directory")

        def list_sync():
            search_pattern = str(dir_path / pattern)
            files = list(itertools.islice(glob.iglob(search_pattern), MAX_DIRECTORY_ENTRIES + 1))

            if not files:
                return f"No files found matching {directory}/{pattern}"

            file_list = []
            for file_path in sorted(files):
                path_obj = Path(file_path)
                try:
                    path_obj.resolve().relative_to(workspace_root)
                except ValueError:
                    continue
                rel_path = str(Path(file_path).relative_to(dir_path))

                if path_obj.is_dir():
                    if show_details:
                        # Count files in directory
                        try:
                            dir_files = list(path_obj.iterdir())
                            file_count = len([f for f in dir_files if f.is_file()])
                            dir_count = len([f for f in dir_files if f.is_dir()])
                            details = (
                                f" ({file_count} files, {dir_count} dirs)" if file_count > 0 or dir_count > 0 else ""
                            )
                            file_list.append(f"📁 {rel_path}/{details}")
                        except (PermissionError, OSError):
                            file_list.append(f"📁 {rel_path}/")
                    else:
                        file_list.append(f"📁 {rel_path}/")
                else:
                    if show_details:
                        try:
                            file_stat = path_obj.stat()
                            size = file_stat.st_size
                            mtime = file_stat.st_mtime

                            # Format file size
                            if size < 1024:
                                size_str = f"{size}B"
                            elif size < 1024 * 1024:
                                size_str = f"{size / 1024:.1f}KB"
                            elif size < 1024 * 1024 * 1024:
                                size_str = f"{size / (1024 * 1024):.1f}MB"
                            else:
                                size_str = f"{size / (1024 * 1024 * 1024):.1f}GB"

                            date_str = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")

                            # Get file extension
                            ext = path_obj.suffix.lower()

                            file_list.append(f"📄 {rel_path} ({size_str}, {ext}, {date_str})")
                        except (PermissionError, OSError):
                            file_list.append(f"📄 {rel_path}")
                    else:
                        file_list.append(f"📄 {rel_path}")

            if len(files) > MAX_DIRECTORY_ENTRIES or len(file_list) > MAX_DIRECTORY_ENTRIES:
                file_list = file_list[:MAX_DIRECTORY_ENTRIES]
                file_list.append("... [truncated, additional entries omitted] ...")
            return "\n".join(file_list)

        result = await run_with_timeout(
            list_sync,
            timeout_type="file_operations",
            wrap_errors=False,
        )
        logger.info(f"List files: Successfully listed files in {dir_path} with pattern {pattern}")
        return result
    except ToolError:
        raise
    except Exception as e:
        logger.error(f"Error listing files in {directory}: {e}")
        raise ToolError(tool_name="list_directory", message=f"Error listing files in {directory}: {e}") from e


@tool(
    name="write_file",
    label="Write File",
    description="Create or overwrite a tenant/user workspace file and return it as a downloadable attachment.",
    tags=["file", "filesystem", "write", "attachment"],
    group="File Operations",
    icon="document_text",
    require_approval=True,
)
async def write_file(path: FileToolPath, content: FileToolContent) -> dict[str, Any]:
    """Create or overwrite a workspace file.

    Args:
        path: The workspace-relative file path to write.
        content: Content to write.

    Returns:
        Structured write status and the persisted attachment metadata.
    """
    try:
        path = _validate_text_field(
            path,
            field_name="path",
            tool_name="write_file",
            max_chars=MAX_FILE_PATH_CHARS,
            required=True,
            reject_surrounding_whitespace=True,
        )
        content = _validate_text_field(
            content,
            field_name="content",
            tool_name="write_file",
            max_chars=MAX_FILE_WRITE_CHARS,
            preserve_whitespace=True,
        )
        return await _write_file(path, content)
    except ToolError:
        raise
    except Exception as e:
        logger.error(f"Write file failed: {e}")
        raise ToolError(tool_name="write_file", message=f"Write file failed: {e}") from e


@tool(
    name="edit_file",
    label="Edit File",
    description="Replace exact text in a tenant/user workspace file.",
    tags=["file", "filesystem", "edit"],
    group="File Operations",
    icon="pencil_square",
    require_approval=True,
)
async def edit_file(path: FileToolPath, old_text: FileToolContent, new_text: FileToolContent) -> str:
    """Replace exact text in a workspace file.

    Args:
        path: The workspace-relative file path to edit.
        old_text: Exact text to replace.
        new_text: Replacement text. May be empty to delete the matched text.

    Returns:
        Result of the edit operation.
    """
    try:
        path = _validate_text_field(
            path,
            field_name="path",
            tool_name="edit_file",
            max_chars=MAX_FILE_PATH_CHARS,
            required=True,
            reject_surrounding_whitespace=True,
        )
        old_text = _validate_text_field(
            old_text,
            field_name="old_text",
            tool_name="edit_file",
            max_chars=MAX_FILE_WRITE_CHARS,
            preserve_whitespace=True,
        )
        new_text = _validate_text_field(
            new_text,
            field_name="new_text",
            tool_name="edit_file",
            max_chars=MAX_FILE_WRITE_CHARS,
            preserve_whitespace=True,
        )
        return await _edit_file(path, old_text, new_text)
    except ToolError:
        raise
    except Exception as e:
        logger.error(f"Edit file failed: {e}")
        raise ToolError(tool_name="edit_file", message=f"Edit file failed: {e}") from e


@tool(
    name="search_attachments",
    label="Search Attachments",
    description=(
        "Find uploaded attachments by filename substring (query), file_type, or conversation, "
        "or look up one by file_id (UUID). "
        "Covers only files uploaded to or saved in AgentFlow conversations, not files in connected systems such as "
        "email attachments; use that system's tools for those. "
        "query is filename text only — never a file UUID (use file_id, or read_file for content). "
        "Empty filters list up to `limit` attachments (default 10, max "
        f"{MAX_ATTACHMENT_SEARCH_LIMIT}). Returns metadata; use read_file(file_id) for contents."
    ),
    tags=["file", "attachment", "search", "upload"],
    group="File Operations",
    icon="aws_s3",
)
async def search_attachments(
    query: AttachmentSearchText = "",
    file_type: AttachmentSearchText = "",
    attachment_conversation_id: AttachmentConversationId = "",
    file_id: AttachmentFileId = "",
    limit: AttachmentSearchLimit = 10,
) -> str:
    """Search or look up uploaded file attachments.

    Args:
        query: Filename substring. Empty string lists up to ``limit`` (with other filters empty).
            Do not pass a UUID here — use ``file_id`` or ``read_file``.
        file_type: Filter by extension (.pdf, .csv, …). Empty = any.
        attachment_conversation_id: Filter by conversation. Empty = any.
        file_id: Exact attachment UUID. Do not combine with query/filters.
        limit: Max results for list/search (default 10, max
            ``MAX_ATTACHMENT_SEARCH_LIMIT``). Unused for ``file_id`` lookup.

    Returns:
        Matching attachment metadata as a formatted string.
    """
    tool_name = "search_attachments"
    try:
        query = _validate_text_field(
            query,
            field_name="query",
            tool_name=tool_name,
            max_chars=MAX_ATTACHMENT_SEARCH_CHARS,
            reject_surrounding_whitespace=True,
        )
        file_type = _validate_text_field(
            file_type,
            field_name="file_type",
            tool_name=tool_name,
            max_chars=MAX_ATTACHMENT_SEARCH_CHARS,
            reject_surrounding_whitespace=True,
        )
        attachment_conversation_id = _validate_text_field(
            attachment_conversation_id,
            field_name="attachment_conversation_id",
            tool_name=tool_name,
            max_chars=MAX_ATTACHMENT_CONVERSATION_ID_CHARS,
            reject_surrounding_whitespace=True,
        )
        file_id = _validate_text_field(
            file_id,
            field_name="file_id",
            tool_name=tool_name,
            max_chars=MAX_ATTACHMENT_FILE_ID_CHARS,
            reject_surrounding_whitespace=True,
        )
        limit = validate_integer_range(
            limit,
            field_name="limit",
            tool_name=tool_name,
            minimum=1,
            maximum=MAX_ATTACHMENT_SEARCH_LIMIT,
        )

        tenant_id = get_tenant_id()
        if not tenant_id:
            raise ToolError(tool_name=tool_name, message="Tenant context is required")

        if file_id:
            if query or file_type or attachment_conversation_id:
                raise ToolError(
                    tool_name=tool_name,
                    message="file_id cannot be combined with query, file_type, or attachment_conversation_id",
                    error_type="VALIDATION_ERROR",
                    is_retryable=False,
                )
            try:
                validate_attachment_file_id(file_id)
            except ValueError as exc:
                raise ToolError(
                    tool_name=tool_name,
                    message="file_id must be a canonical attachment UUID",
                    error_type="VALIDATION_ERROR",
                    is_retryable=False,
                ) from exc
            metadata = await get_attachment_metadata(file_id, tenant=tenant_id)
            if not metadata:
                raise ToolError(
                    tool_name=tool_name,
                    message=f"Attachment not found for file_id '{file_id}'",
                    error_type="NOT_FOUND",
                    is_retryable=False,
                )
            await _require_attachment_read_access(metadata, file_id=file_id, tool_name=tool_name)
            results = [metadata]
        else:
            if query and UUID_PATTERN.match(query):
                raise ToolError(
                    tool_name=tool_name,
                    message=(
                        "query is filename-substring search only. "
                        f"To look up attachment UUID '{query}', pass file_id='{query}'. "
                        f"To read its contents, call read_file('{query}')."
                    ),
                    error_type="VALIDATION_ERROR",
                    is_retryable=False,
                )
            is_tenant_admin = get_is_tenant_admin()
            viewer_user_id = None if is_tenant_admin else get_user_id()
            if not is_tenant_admin and viewer_user_id is None:
                raise ToolError(
                    tool_name=tool_name,
                    message="User context is required to search attachments",
                    error_type="ACCESS_DENIED",
                    is_retryable=False,
                )
            results = await search_attachment_files(
                query=query,
                file_type=file_type,
                conversation_id=attachment_conversation_id,
                agent_id="",
                limit=limit,
                viewer_user_id=viewer_user_id,
                tenant=tenant_id,
            )

        if not results:
            if not query and not file_type and not attachment_conversation_id:
                return (
                    f"No file attachments are visible (limit={limit}). "
                    "Upload files first, or raise limit if more may exist."
                )
            return (
                f"No attachments found matching your criteria (limit={limit}). "
                f"Search parameters: query={query!r}, file_type={file_type!r}, "
                f"attachment_conversation_id={attachment_conversation_id!r}"
            )

        if file_id:
            result_lines = ["Found 1 attachment:\n"]
        else:
            result_lines = [f"Found {len(results)} attachment(s) (limit={limit}):\n"]
        for i, file_info in enumerate(results, 1):
            size = file_info["file_size"]
            estimated_tokens = file_info.get("estimated_tokens")
            tokens_display = f"{estimated_tokens:,}" if isinstance(estimated_tokens, int) else "unknown"
            if size < 1024:
                size_str = f"{size}B"
            elif size < 1024 * 1024:
                size_str = f"{size / 1024:.1f}KB"
            elif size < 1024 * 1024 * 1024:
                size_str = f"{size / (1024 * 1024):.1f}MB"
            else:
                size_str = f"{size / (1024 * 1024 * 1024):.1f}GB"

            upload_date = file_info["uploaded_at"][:19].replace("T", " ")
            summary = file_info.get("summary") or "No extracted summary."
            result_lines.append(
                f"{i}. **{file_info['original_name']}** ({file_info['file_type']})\n"
                f"   File ID: `{file_info['file_id']}`\n"
                f"   Size: {size_str} (~{tokens_display} tokens)\n"
                f"   State: {file_info.get('processing_status') or 'ready'}\n"
                f"   Summary: {summary}\n"
                f"   Uploaded: {upload_date}\n"
            )
            if file_info.get("processing_error"):
                result_lines.append(f"   Attachment note: {file_info['processing_error']}\n")
        result_lines.append('Use read_file("<file_id>") to read any of these files.')
        return "\n".join(result_lines)

    except ToolError:
        raise
    except Exception as e:
        logger.error(f"Error searching attachments: {e}")
        raise ToolError(tool_name=tool_name, message=f"Error searching attachments: {e}") from e


async def _write_file(path: str, content: str) -> dict[str, Any]:
    """Write content to a file and persist the same bytes as an attachment."""
    if len(content) > MAX_FILE_WRITE_CHARS:
        raise ToolError(
            tool_name="write_file",
            message=f"content exceeds the maximum allowed size of {MAX_FILE_WRITE_CHARS} characters",
        )
    file_path = _resolve_workspace_path(path, allow_missing=True)
    _ensure_private_directory(file_path.parent)

    def write_sync() -> None:
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(content)
        _ensure_private_file(file_path)

    await run_with_timeout(
        write_sync,
        timeout_type="file_operations",
        wrap_errors=False,
    )
    content_bytes = content.encode("utf-8")
    attachment = await ingest_bytes(
        content_bytes=content_bytes,
        filename=file_path.name,
        content_type=mimetypes.guess_type(file_path.name)[0] or "application/octet-stream",
        agent_id=get_agent_id() or "universal",
        conversation_id=get_conversation_id(),
        tenant=get_tenant_id(),
        source=WORKSPACE_FILE_SOURCE_TAG,
        uploaded_by_user_id=get_user_id(),
    )
    result = {
        "message": f"Successfully wrote {len(content)} characters to {path}",
        "path": path,
        "bytes_written": len(content_bytes),
        "attachment": attachment,
    }
    logger.info(f"Write file: {result['message']} (attachment={attachment['file_id']})")
    return result


async def _edit_file(path: str, old_text: str, new_text: str) -> str:
    """Make targeted changes to a file."""
    if old_text == "":
        raise ToolError(tool_name="edit_file", message="old_text is required")
    if len(old_text) > MAX_FILE_WRITE_CHARS or len(new_text) > MAX_FILE_WRITE_CHARS:
        raise ToolError(tool_name="edit_file", message="edit text exceeds the maximum allowed size")
    file_path = _resolve_workspace_path(path, allow_missing=True)

    if not file_path.exists():
        raise ToolError(tool_name="edit_file", message=f"File not found at {path}")
    if not file_path.is_file():
        raise ToolError(tool_name="edit_file", message=f"{path} is not a file")

    def edit_sync():
        with open(file_path, encoding="utf-8", errors="replace") as f:
            content = f.read()

        if old_text not in content:
            raise ToolError(tool_name="edit_file", message=f"The specified text was not found in {path}")

        count = content.count(old_text)
        new_content = content.replace(old_text, new_text)
        if len(new_content) > MAX_FILE_WRITE_CHARS:
            raise ToolError(
                tool_name="edit_file",
                message=f"edited file would exceed the maximum allowed size of {MAX_FILE_WRITE_CHARS} characters",
            )

        with open(file_path, "w", encoding="utf-8") as f:
            f.write(new_content)
        _ensure_private_file(file_path)

        if count > 1:
            return f"Warning: Found {count} occurrences. All were replaced in {path}"
        else:
            return f"Successfully edited {path}"

    result = await run_with_timeout(
        edit_sync,
        timeout_type="file_operations",
        wrap_errors=False,
    )
    logger.info(f"Edit file: {result}")
    return result
