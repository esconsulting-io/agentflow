"""
File ingestion and metadata management for attachments.

Handles the processing pipeline: upload -> parse -> validate -> store metadata.
Metadata is stored in PostgreSQL database (attachments table).
"""

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import re
from typing import Any
import uuid

import litellm
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import DEFAULT_AGENT_LLM_MODEL
from framework.attachments.parsers import MAX_TEXT_LENGTH, FileParser, TextParser, get_parser
from framework.attachments.policy import (
    ATTACHMENT_ERROR_IMAGE_TOO_LARGE_FOR_VISION,
    ATTACHMENT_ERROR_PARSE_FAILED,
    ATTACHMENT_ERROR_PROCESSING_FAILED,
    ATTACHMENT_STATUS_PROCESSING,
    ATTACHMENT_STATUS_READY,
    ATTACHMENT_STATUS_UNAVAILABLE,
    MAX_ATTACHMENT_CONTEXT_TOKENS,
    MAX_ATTACHMENT_FILE_COUNT,
    MAX_ATTACHMENT_FILE_SIZE_BYTES,
)
from framework.context.tool_context import get_tenant_id
from framework.database.base import AttachmentData
from framework.execution.runtime_partition import current_runtime_scope_partition
from framework.llm.litellm_errors import is_litellm_exception
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import FileType
from framework.services.s3_service import get_s3_service
from framework.utils.datetime_utils import iso_or_none, utc_now_naive
from framework.vision.image_utils import (
    determine_detail_level,
    encode_image_to_base64,
    get_image_mime_type,
    validate_image_file_async,
)
from framework.vision.types import MAX_IMAGE_SIZE, VISION_FILE_TYPES

logger = get_logger()

# Configuration constants
ATTACHMENT_EXCERPT_MAX_CHARS = 280
ATTACHMENT_CLEANUP_BATCH_SIZE = 100

# A run of the characters ``str.split()`` separates on the complement of. For
# ``str`` patterns ``\s`` is exactly ``str.isspace()``, so collapsing these
# runs is the same normalization ``" ".join(text.split())`` performs.
_EXCERPT_WORD = re.compile(r"\S+")


def _normalize_excerpt_prefix(text: str) -> str:
    """Collapse whitespace in only as much of ``text`` as the excerpt can use.

    The excerpt reads at most ``ATTACHMENT_EXCERPT_MAX_CHARS`` normalized
    characters plus whether any follow. Normalizing all of ``text`` builds one
    string per word, which for a large parsed preview costs about eleven times
    its size in memory. Walk words lazily instead, copy no more of each than
    the budget still needs, and stop one character past the bound. The result
    is a prefix of the full normalization, so the excerpt is unchanged.
    """
    words: list[str] = []
    used = 0
    for match in _EXCERPT_WORD.finditer(text):
        if used > ATTACHMENT_EXCERPT_MAX_CHARS:
            break
        if words:
            used += 1  # the space that joins this word to the previous one
        start = match.start()
        word = text[start : min(match.end(), start + ATTACHMENT_EXCERPT_MAX_CHARS + 1)]
        words.append(word)
        used += len(word)
    return " ".join(words)


# Token counting is CPU-bound and linear in input length, and it runs inside the
# upload request. Every preview parser bounds its text far below this, so text
# past the guard means a parser lost its bound rather than a legitimate
# document. Estimate conservatively instead of spending minutes in the
# tokenizer. This bounds CPU only: by the time the string is here the parser has
# already allocated it, which is why the parsers own the real bound.
MAX_TOKENIZER_INPUT_CHARS = 10 * MAX_TEXT_LENGTH


def build_attachment_excerpt(text: str) -> tuple[str, bool]:
    """Return normalized hover-card text within the public response bound."""
    normalized = _normalize_excerpt_prefix(str(text or ""))
    if len(normalized) <= ATTACHMENT_EXCERPT_MAX_CHARS:
        return normalized, False

    content_limit = ATTACHMENT_EXCERPT_MAX_CHARS - 1
    candidate = normalized[: content_limit + 1]
    final_space = candidate.rfind(" ")
    cutoff = final_space if final_space >= int(content_limit * 0.7) else content_limit
    return f"{normalized[:cutoff].rstrip()}…", True


@contextlib.asynccontextmanager
async def _optional_tenant_context(tenant: str | None):
    """Temporarily pin DB tenant context when a helper receives an explicit tenant."""
    if tenant:
        from framework.database.connection import tenant_context

        async with tenant_context(tenant):
            yield
    else:
        yield


def _require_attachment_file_id(file_id: str) -> str:
    if not isinstance(file_id, str):
        raise ValueError("file_id must be a string")
    if not file_id:
        raise ValueError("file_id is required")
    stripped = file_id.strip()
    if file_id != stripped:
        if not stripped:
            raise ValueError("file_id is required")
        raise ValueError("file_id cannot contain surrounding whitespace")
    return file_id


def _is_vision_attachment_metadata(metadata: dict[str, Any]) -> bool:
    file_type = str(metadata.get("file_type") or "").lower()
    return file_type in VISION_FILE_TYPES


async def _build_vision_image_payload(file_path: str, metadata: dict[str, Any]) -> dict[str, str] | None:
    """Build a transient vision image payload while the downloaded file still exists."""
    if not _is_vision_attachment_metadata(metadata):
        return None
    if not await validate_image_file_async(file_path):
        logger.warning(
            f"Attachment {metadata.get('file_id') or '<unknown>'} cannot be prepared for vision from {file_path}"
        )
        return None

    base64_image = encode_image_to_base64(file_path)
    if not base64_image:
        return None

    mime_type = get_image_mime_type(file_path)
    return {
        "url": f"data:{mime_type};base64,{base64_image}",
        "mime_type": mime_type,
        "detail": determine_detail_level(file_path, "auto"),
    }


async def _upload_to_attachment_s3(
    s3_service: Any,
    local_file_path: str,
    *,
    file_id: str,
    agent_id: str,
    conversation_id: str | None,
    original_filename: str,
    extra_metadata: dict[str, str] | None = None,
    content_type: str | None = None,
) -> str:
    """Upload a file to the attachment S3 prefix and return the S3 key.

    Centralizes the per-(agent_id, conversation_id) path layout so
    :func:`ingest_file` and :func:`ingest_bytes` agree on where attachments live.
    """
    s3_conv_id = conversation_id or "unassigned"
    metadata: dict[str, str] = {
        "file_id": file_id,
        "agent_id": agent_id,
        "conversation_id": conversation_id or "",
        "original_name": original_filename,
    }
    if extra_metadata:
        metadata.update(extra_metadata)

    if agent_id == "universal":
        path_parts = ("universal", s3_conv_id, f"{file_id}_{original_filename}")
    else:
        path_parts = (f"{agent_id}_{s3_conv_id}", f"{file_id}_{original_filename}")

    return await s3_service.upload_file(
        local_file_path,
        "attachments",
        *path_parts,
        metadata=metadata,
        content_type=content_type,
    )


async def _save_metadata_or_rollback_s3(
    metadata: dict[str, Any],
    *,
    s3_service: Any,
    s3_key: str,
    tenant: str,
) -> None:
    """Persist attachment metadata; delete the S3 object if the DB write fails."""
    try:
        await save_attachment_metadata(metadata, tenant=tenant)
    except asyncio.CancelledError:
        # Cancellation can arrive after the database committed but before the
        # await resumed. Preserve the object when the commit state is unknown;
        # a later reconciliation can remove an untracked object safely.
        try:
            persisted = await get_attachment_metadata(metadata["file_id"], tenant=tenant)
        except BaseException:  # noqa: BLE001 - unknown commit state requires preservation
            persisted = True
        if persisted is None:
            try:
                await s3_service.delete_file(s3_key)
            except Exception:  # noqa: BLE001 - cleanup must not mask cancellation
                logger.warning(f"Failed to clean up S3 object {s3_key} after cancelled DB write", exc_info=True)
        raise
    except BaseException:  # noqa: BLE001 - cleanup must run before cancellation propagates
        file_id = metadata.get("file_id")
        logger.error(f"Attachment metadata insert failed for {file_id}; deleting orphaned S3 object {s3_key}")
        try:
            await s3_service.delete_file(s3_key)
        except Exception:  # noqa: BLE001 - cleanup must not mask the primary DB failure
            logger.warning(f"Failed to clean up S3 object {s3_key} after DB failure", exc_info=True)
        raise


async def count_attachment_tokens(text: str, model: str = "gpt-5.4") -> int:
    """
    Count parsed attachment text tokens with LiteLLM's local tokenizer.

    This is a preflight context-budget guard, not provider usage from a model
    call. ``litellm.token_counter`` is CPU-bound, so it is offloaded to a worker
    thread to keep the request event loop responsive.
    """
    target_model = model or DEFAULT_AGENT_LLM_MODEL
    try:
        return await asyncio.to_thread(litellm.token_counter, model=target_model, text=text)
    except Exception as e:  # noqa: BLE001 - preserve provider exception classification
        if is_litellm_exception(e):
            raise
        raise RuntimeError(f"Token counting failed for model '{target_model}': {e}") from e


async def _parse_attachment(parser: FileParser, file_path: str, *, full: bool = False) -> dict[str, Any]:
    """Parse an attachment through the parser's explicit preview/full contract."""
    return await (parser.parse_full(file_path) if full else parser.parse(file_path))


def _parser_returned_error(parsed_content: dict[str, Any]) -> bool:
    """Recognize legacy parsers that return an error-shaped result."""
    summary = str(parsed_content.get("summary") or "")
    return summary.startswith("Error reading ")


def _conservative_attachment_token_estimate(text: str) -> int:
    """Return a safe upper bound when local token counting is unavailable."""
    return max(1, len(text.encode("utf-8")))


async def ingest_file(
    file_path: str,
    original_filename: str,
    agent_id: str,
    conversation_id: str | None,
    tenant: str,
    uploaded_by_user_id: str | None = None,
    source: str | None = None,
    source_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Ingest file and return parsed content with metadata.

    Args:
        file_path: Path to the uploaded file
        original_filename: Original filename from upload
        agent_id: ID of the agent
        conversation_id: ID of the conversation
        tenant: Tenant name for S3 bucket scoping
        source: Optional provenance tag persisted in attachment metadata.
            ``"chart_png"`` skips vision-LLM analysis on PNG uploads — chart
            screenshots are storage-only and never feed back into agent context.
        source_metadata: Optional sanitized provenance details for the source
            system. Callers must not include private URLs or credentials.

    Returns:
        Dict with file_id, metadata, and content

    Raises:
        ValueError: If file is invalid or too large
    """
    normalized_tenant = tenant.strip()
    if not normalized_tenant:
        raise ValueError("tenant is required for attachment ingestion")

    # Validate file exists
    if not os.path.exists(file_path):
        raise ValueError(f"File not found: {file_path}")

    # Validate file size before allocating parser/S3 work. This is the one
    # upload rejection boundary; parsed-content limits are represented on the
    # persisted attachment instead of rejecting the original.
    file_size = os.path.getsize(file_path)
    if file_size > MAX_ATTACHMENT_FILE_SIZE_BYTES:
        raise ValueError(
            f"File too large: {file_size / 1024 / 1024:.1f}MB (max: {MAX_ATTACHMENT_FILE_SIZE_BYTES / 1024 / 1024}MB)"
        )

    # Detect file type
    ext = Path(original_filename).suffix.lower()
    if not FileType.is_supported(ext):
        raise ValueError(f"Unsupported file type: {ext}")

    file_type = FileType(ext)

    content_hash = None
    if file_type == FileType.PPTX:

        def hash_original() -> str:
            with Path(file_path).open("rb") as original:
                return hashlib.file_digest(original, "sha256").hexdigest()

        content_hash = await asyncio.to_thread(hash_original)

    file_id = str(uuid.uuid4())
    s3_service = get_s3_service(normalized_tenant)
    s3_key = await _upload_to_attachment_s3(
        s3_service,
        file_path,
        file_id=file_id,
        agent_id=agent_id,
        conversation_id=conversation_id,
        original_filename=original_filename,
    )

    base_metadata = {
        "file_id": file_id,
        "original_name": original_filename,
        "file_type": file_type.value,
        "file_size": file_size,
        "content_hash": content_hash,
        "agent_id": agent_id,
        "conversation_id": conversation_id,
        "uploaded_by_user_id": uploaded_by_user_id,
        "uploaded_at": datetime.now(timezone.utc).isoformat(),
        "estimated_tokens": 0,
        "summary": "",
        "text_excerpt": "",
        "text_excerpt_truncated": False,
        "content_preview_truncated": False,
        "file_path": file_path,
        "s3_key": s3_key,
        "source": source,
        "source_metadata": source_metadata,
        "processing_status": ATTACHMENT_STATUS_PROCESSING,
        "processing_error_code": None,
        "processing_error": None,
    }

    # Make the original, UUID, title, and processing state durable before any
    # parser or tokenizer work. The endpoint still returns after processing,
    # but a worker cancellation or process failure cannot leave an untracked
    # S3 object and a later retry can observe that processing is incomplete.
    await _save_metadata_or_rollback_s3(
        base_metadata,
        s3_service=s3_service,
        s3_key=s3_key,
        tenant=normalized_tenant,
    )

    try:
        # Exports and requested inspection images store original pixels without
        # a separate vision-caption call. Their consumers read the image directly.
        if source in {"chart_png", "artifact_image"}:
            from framework.attachments.parsers import ImageParser

            if not isinstance(get_parser(file_path), ImageParser):
                raise ValueError(f"{source} source requires an image upload, got {file_type.value}")
            parsed_content = ImageParser().parse_metadata_only(file_path, original_filename)
        else:
            parser = get_parser(file_path)
            parsed_content = await _parse_attachment(parser, file_path)

        if _parser_returned_error(parsed_content):
            raise ValueError(str(parsed_content.get("summary") or "Attachment parsing failed"))

        # Count parsed text for prompt budgeting. A document over the per-file
        # inline limit remains a valid stored original; the prompt formatter
        # bounds its inline body and read_attachment provides full paginated access.
        parsed_text = parsed_content["text"]
        if isinstance(parsed_text, str) and len(parsed_text) > MAX_TOKENIZER_INPUT_CHARS:
            token_count = _conservative_attachment_token_estimate(parsed_text)
            parsed_content["content_preview_truncated"] = True
            logger.warning(
                f"Attachment {file_id} parsed to an unbounded preview; estimating tokens instead of counting them",
                event="attachment.ingest.token_count_guarded",
                data={"parsed_chars": len(parsed_text), "limit_chars": MAX_TOKENIZER_INPUT_CHARS},
            )
        else:
            try:
                token_count = await count_attachment_tokens(parsed_text)
            except Exception as token_error:  # noqa: BLE001 - preserve parsed content on tokenizer outages
                is_token_count_failure = (
                    isinstance(token_error, RuntimeError) and str(token_error).startswith("Token counting failed")
                ) or is_litellm_exception(token_error)
                if not is_token_count_failure or not isinstance(parsed_text, str):
                    raise
                token_count = _conservative_attachment_token_estimate(parsed_text)
                logger.warning(
                    f"Attachment token counting failed for {file_id}; using a conservative character estimate",
                    event="attachment.ingest.token_count_fallback",
                    data={"error_type": type(token_error).__name__},
                )
        text_excerpt, text_excerpt_truncated = build_attachment_excerpt(parsed_content["text"])
        processing_status = ATTACHMENT_STATUS_READY
        processing_error_code = None
        processing_error = None
        if (
            source not in {"chart_png", "artifact_image"}
            and file_type.value in VISION_FILE_TYPES
            and file_size > MAX_IMAGE_SIZE
        ):
            processing_status = ATTACHMENT_STATUS_UNAVAILABLE
            processing_error_code = ATTACHMENT_ERROR_IMAGE_TOO_LARGE_FOR_VISION
            processing_error = (
                f"This image is larger than the {MAX_IMAGE_SIZE / 1024 / 1024:.0f}MB vision limit, "
                "so its contents were not prepared for the agent. The original remains available by "
                "attachment UUID and can still be downloaded."
            )
        metadata = {
            **base_metadata,
            "estimated_tokens": token_count,
            "summary": parsed_content.get("summary", ""),
            "text_excerpt": text_excerpt,
            "text_excerpt_truncated": text_excerpt_truncated,
            "content_preview_truncated": bool(
                parsed_content.get("content_preview_truncated", False) or token_count > MAX_ATTACHMENT_CONTEXT_TOKENS
            ),
            "processing_status": processing_status,
            "processing_error_code": processing_error_code,
            "processing_error": processing_error,
        }
        response_content = parsed_content
    except asyncio.CancelledError:
        cancellation_error = (
            "Processing was cancelled before this file could be prepared for the agent. The original remains "
            "available by attachment UUID and can still be downloaded."
        )
        try:
            await update_attachment_metadata(
                {
                    **base_metadata,
                    "processing_status": ATTACHMENT_STATUS_UNAVAILABLE,
                    "processing_error_code": ATTACHMENT_ERROR_PROCESSING_FAILED,
                    "processing_error": cancellation_error,
                },
                tenant=normalized_tenant,
            )
        except Exception:  # noqa: BLE001 - cancellation must remain the primary outcome
            logger.error(
                f"Could not mark cancelled attachment {file_id} unavailable",
                event="attachment.ingest.cancellation_recovery_failed",
                exc_info=True,
            )
        raise
    except Exception:  # noqa: BLE001 - preserve the original for every parser failure
        # The original is already durable. Persist a safe, user-actionable
        # unavailable state so the UUID remains visible and retrievable.
        error_code = ATTACHMENT_ERROR_PARSE_FAILED
        error_message = (
            "We couldn't extract text from this file. The original remains available by attachment UUID "
            "and can still be downloaded."
        )
        metadata = {
            **base_metadata,
            "processing_status": ATTACHMENT_STATUS_UNAVAILABLE,
            "processing_error_code": error_code,
            "processing_error": error_message,
        }
        response_content = {"text": "", "summary": error_message}
        logger.warning(
            f"Attachment {file_id} stored but parsing was unavailable",
            event="attachment.ingest.parse_unavailable",
            data={"error_code": error_code},
        )

    # Persistence is deliberately outside the parser exception boundary. A DB
    # failure is a failed upload, but the original row and S3 object already
    # exist. Make a best-effort terminal state visible before returning the
    # persistence error so a transient second write does not strand the file as
    # permanently processing.
    try:
        await update_attachment_metadata(metadata, tenant=normalized_tenant)
    except BaseException:  # noqa: BLE001 - terminal recovery must run before cancellation propagates
        recovery_metadata = {
            **base_metadata,
            "processing_status": ATTACHMENT_STATUS_UNAVAILABLE,
            "processing_error_code": ATTACHMENT_ERROR_PROCESSING_FAILED,
            "processing_error": (
                "We couldn't finish processing this file. The original remains available by attachment UUID "
                "and can still be downloaded."
            ),
        }
        try:
            await update_attachment_metadata(recovery_metadata, tenant=normalized_tenant)
        except Exception:
            logger.error(
                f"Could not mark attachment {file_id} unavailable after metadata persistence failed",
                event="attachment.ingest.recovery_failed",
                exc_info=True,
            )
        raise

    if metadata.get("processing_status") == ATTACHMENT_STATUS_READY:
        logger.info(
            f"Ingested file: {original_filename} ({file_type.value}) "
            f"-> {metadata['estimated_tokens']:,} tokens for {agent_id}/{conversation_id}"
        )

    if file_type == FileType.PPTX and metadata.get("processing_status") == ATTACHMENT_STATUS_READY:
        from framework.services.slide_deck_jobs import enqueue_slide_deck

        try:
            await enqueue_slide_deck(file_id, tenant=normalized_tenant, user_id=uploaded_by_user_id)
        except Exception:  # noqa: BLE001 - native evidence remains usable; explicit view_slides can prepare a cold deck
            logger.exception("Slide asset preparation could not be queued", event="attachment.slides.queue_failed")

    return {"file_id": file_id, "metadata": metadata, "content": response_content}


async def save_attachment_metadata(metadata: dict[str, Any], tenant: str | None = None) -> None:
    """Save metadata for a single attachment to database."""
    from framework.database.base import AttachmentData
    from framework.database.connection import get_database
    from framework.utils.datetime_utils import utc_now_naive

    async with _optional_tenant_context(tenant):
        db = await get_database()

        uploaded_at = metadata.get("uploaded_at")
        if isinstance(uploaded_at, str):
            parsed = datetime.fromisoformat(uploaded_at)
            uploaded_at = parsed.replace(tzinfo=None)
        elif uploaded_at is None:
            uploaded_at = utc_now_naive()
        elif hasattr(uploaded_at, "tzinfo") and uploaded_at.tzinfo is not None:
            uploaded_at = uploaded_at.replace(tzinfo=None)

        attachment_data = AttachmentData(
            id=metadata["file_id"],
            conversation_id=metadata["conversation_id"],
            part_id=None,
            filename=metadata["original_name"],
            file_type=metadata["file_type"],
            file_size=metadata["file_size"],
            content_type=metadata.get("content_type"),
            file_path=metadata.get("file_path", ""),
            metadata=_attachment_extra_metadata(metadata),
            uploaded_at=uploaded_at,
        )

        await db.create_attachment(attachment_data)
    logger.debug(f"Saved attachment {metadata['file_id']} to database")


def _attachment_extra_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """Build the JSON metadata shared by attachment create and update paths."""
    return {
        "agent_id": metadata.get("agent_id"),
        "conversation_id": metadata.get("conversation_id"),
        "uploaded_by_user_id": metadata.get("uploaded_by_user_id"),
        "estimated_tokens": metadata.get("estimated_tokens"),
        "summary": metadata.get("summary"),
        "text_excerpt": metadata.get("text_excerpt"),
        "text_excerpt_truncated": metadata.get("text_excerpt_truncated"),
        "content_preview_truncated": metadata.get("content_preview_truncated", False),
        "s3_key": metadata.get("s3_key"),
        "source": metadata.get("source"),
        "source_metadata": metadata.get("source_metadata"),
        "content_hash": metadata.get("content_hash"),
        "processing_status": metadata.get("processing_status", ATTACHMENT_STATUS_READY),
        "processing_error_code": metadata.get("processing_error_code"),
        "processing_error": metadata.get("processing_error"),
    }


async def update_attachment_metadata(metadata: dict[str, Any], tenant: str | None = None) -> None:
    """Persist processing results without replacing the original attachment row."""
    from framework.database.connection import get_database

    async with _optional_tenant_context(tenant):
        db = await get_database()
        updated = await db.update_attachment_metadata(metadata["file_id"], _attachment_extra_metadata(metadata))
        if not updated:
            raise RuntimeError(f"Attachment metadata row not found: {metadata['file_id']}")
    logger.debug(f"Updated attachment {metadata['file_id']} metadata")


async def find_existing_attachment_by_hash(
    conversation_id: str,
    source: str,
    content_hash: str,
    filename: str,
    content_type: str,
    tenant: str,
) -> dict[str, Any] | None:
    """Return an existing attachment row with matching ``(source, filename, content_type, content_hash)``.

    Used by :func:`ingest_bytes` to short-circuit re-uploads of the same file
    within the same conversation. The name and type are part of a file's
    identity: identical bytes saved under another name are a different file.
    Returns the compact ``{file_id, name, size, content_type}`` shape so callers
    can drop straight into a draft attachment.

    The database applies the exact metadata filters before the result limit so
    duplicate detection is not dependent on how many attachments the
    conversation already contains.
    """
    from framework.database.connection import get_database

    normalized_tenant = tenant.strip()
    if not normalized_tenant:
        raise ValueError("tenant is required to look up existing attachments")

    normalized_hash = content_hash.strip()
    if not normalized_hash:
        raise ValueError("content_hash is required to look up existing attachments")

    normalized_source = source.strip()
    if not normalized_source:
        raise ValueError("source is required to look up existing attachments")

    if not conversation_id:
        return None

    async with _optional_tenant_context(normalized_tenant):
        db = await get_database()
        rows = await db.search_attachments(
            conversation_id=conversation_id,
            source=normalized_source,
            content_hash=normalized_hash,
            filename=filename,
            content_type=content_type,
            limit=1,
        )

        if not rows:
            return None

        row = rows[0]
        if not row.content_type:
            # Dedup matches rely on ingest_bytes-written rows, which always
            # persist content_type — a missing value means the row was
            # written through a path that should not be reachable here.
            raise RuntimeError(f"Dedup hit for attachment {row.id} but content_type is missing; refusing to return")
        return {
            "file_id": row.id,
            "name": row.filename,
            "size": row.file_size,
            "content_type": row.content_type,
        }

    return None


async def ingest_bytes(
    content_bytes: bytes,
    filename: str,
    content_type: str,
    agent_id: str,
    conversation_id: str | None,
    tenant: str,
    source: str,
    uploaded_by_user_id: str | None = None,
    max_size_bytes: int | None = None,
) -> dict[str, Any]:
    """Persist already-formatted bytes as an attachment.

    Sibling to :func:`ingest_file`. The file pipeline parses, summarizes, and
    token-counts uploads so they can flow into LLM context. Materialized
    attachments (DOCX reports, HTML magazines, CSV/XLSX query results) are the
    inverse — the agent already has the source artifact, so re-parsing is
    pointless. We just need the bytes in S3 and a row in the attachments table
    so the standard email/Slack/meeting attach paths can resolve the file_id.

    Args:
        content_bytes: Raw bytes to persist.
        filename: Filename to display and to use in the S3 key.
        content_type: MIME type (e.g. ``application/vnd.openxmlformats-...``).
        agent_id: Agent that produced the bytes.
        conversation_id: Conversation that produced the bytes (None for universal).
        tenant: Required — tenant name for S3 + DB scoping.
        source: Provenance tag persisted in metadata (e.g. ``"report_docx"``).
        uploaded_by_user_id: Optional user id for access-control.
        max_size_bytes: Optional size cap override for generated artifacts whose
            native formats are larger than normal user-upload parsing limits.

    Returns:
        Dict with file_id, name, size, content_type — small enough for an agent
        to drop directly into ``<draft_email attachments=[...]>``.

    Idempotency: identical bytes ingested twice under the same
    ``(conversation_id, source, filename, content_type)`` resolve to the same
    ``file_id`` via a sha256 dedup lookup. This keeps draft revisions (re-materialize the same artifact
    each turn) from accumulating orphaned S3 objects.
    """
    normalized_tenant = tenant.strip()
    if not normalized_tenant:
        raise ValueError("tenant is required for attachment ingestion")

    cleaned_filename = filename.strip()
    if not cleaned_filename:
        raise ValueError("filename is required for attachment ingestion")

    cleaned_source = source.strip()
    if not cleaned_source:
        raise ValueError("source is required for attachment ingestion")

    file_size = len(content_bytes)
    if file_size == 0:
        raise ValueError("content_bytes is empty")
    size_limit = MAX_ATTACHMENT_FILE_SIZE_BYTES if max_size_bytes is None else max_size_bytes
    if size_limit <= 0:
        raise ValueError("max_size_bytes must be positive when provided")
    if file_size > size_limit:
        raise ValueError(f"Bytes too large: {file_size / 1024 / 1024:.1f}MB (max: {size_limit / 1024 / 1024}MB)")

    content_hash = hashlib.sha256(content_bytes).hexdigest()

    if conversation_id:
        existing = await find_existing_attachment_by_hash(
            conversation_id=conversation_id,
            source=cleaned_source,
            content_hash=content_hash,
            filename=cleaned_filename,
            content_type=content_type,
            tenant=normalized_tenant,
        )
        if existing is not None:
            logger.info(
                "Reused existing attachment for identical bytes",
                event="attachment.ingest_bytes.dedup_hit",
                data={
                    "file_id": existing["file_id"],
                    "source": cleaned_source,
                    "size": file_size,
                    "content_hash": content_hash,
                },
            )
            return existing

    file_id = str(uuid.uuid4())
    ext = Path(cleaned_filename).suffix.lower()

    import tempfile

    temp_dir = tempfile.mkdtemp(prefix="agentflow_save_as_file_")
    temp_path = os.path.join(temp_dir, f"{file_id}_{cleaned_filename}")
    try:
        with open(temp_path, "wb") as fh:
            fh.write(content_bytes)

        s3_service = get_s3_service(normalized_tenant)
        s3_key = await _upload_to_attachment_s3(
            s3_service,
            temp_path,
            file_id=file_id,
            agent_id=agent_id,
            conversation_id=conversation_id,
            original_filename=cleaned_filename,
            extra_metadata={"source": cleaned_source},
            content_type=content_type,
        )

        logger.info(
            "Uploaded save_as_file bytes to S3",
            event="attachment.save_as_file.s3_uploaded",
            data={"s3_key": s3_key, "file_id": file_id, "source": cleaned_source, "size": file_size},
        )

        metadata = {
            "file_id": file_id,
            "original_name": cleaned_filename,
            "file_type": ext,
            "file_size": file_size,
            "content_type": content_type,
            "agent_id": agent_id,
            "conversation_id": conversation_id,
            "uploaded_by_user_id": uploaded_by_user_id,
            "uploaded_at": datetime.now(timezone.utc).isoformat(),
            "estimated_tokens": 0,
            "summary": f"Materialized {cleaned_source}",
            "text_excerpt": "",
            "text_excerpt_truncated": False,
            "file_path": "",
            "s3_key": s3_key,
            "source": cleaned_source,
            "content_hash": content_hash,
        }

        await _save_metadata_or_rollback_s3(
            metadata,
            s3_service=s3_service,
            s3_key=s3_key,
            tenant=normalized_tenant,
        )

        return {
            "file_id": file_id,
            "name": cleaned_filename,
            "size": file_size,
            "content_type": content_type,
        }
    finally:
        import shutil

        shutil.rmtree(temp_dir, ignore_errors=True)


async def get_attachment_metadata(file_id: str, tenant: str | None = None) -> dict[str, Any] | None:
    """Get metadata for a specific attachment from database."""
    from framework.database.connection import get_database

    file_id = _require_attachment_file_id(file_id)
    async with _optional_tenant_context(tenant):
        db = await get_database()
        attachment = await db.get_attachment(file_id)

        if not attachment:
            return None

        return _attachment_metadata(attachment)


def _attachment_metadata(attachment: AttachmentData) -> dict[str, Any]:
    return {
        "file_id": attachment.id,
        "original_name": attachment.filename,
        "file_type": attachment.file_type,
        "file_size": attachment.file_size,
        "content_hash": attachment.metadata.get("content_hash") if attachment.metadata else None,
        "content_type": attachment.content_type,
        "conversation_id": attachment.conversation_id,
        "metadata": attachment.metadata or {},
        "uploaded_at": iso_or_none(attachment.uploaded_at, assume_utc=True),
        "file_path": attachment.file_path,
        "agent_id": attachment.metadata.get("agent_id") if attachment.metadata else None,
        "uploaded_by_user_id": attachment.metadata.get("uploaded_by_user_id") if attachment.metadata else None,
        "estimated_tokens": attachment.metadata.get("estimated_tokens") if attachment.metadata else None,
        "summary": attachment.metadata.get("summary") if attachment.metadata else None,
        "text_excerpt": attachment.metadata.get("text_excerpt") if attachment.metadata else None,
        "text_excerpt_truncated": (attachment.metadata.get("text_excerpt_truncated") if attachment.metadata else None),
        "content_preview_truncated": (
            attachment.metadata.get("content_preview_truncated", False) if attachment.metadata else False
        ),
        "s3_key": attachment.metadata.get("s3_key") if attachment.metadata else None,
        "source": attachment.metadata.get("source") if attachment.metadata else None,
        "processing_status": (
            attachment.metadata.get("processing_status", "ready") if attachment.metadata else "ready"
        ),
        "processing_error_code": (attachment.metadata.get("processing_error_code") if attachment.metadata else None),
        "processing_error": attachment.metadata.get("processing_error") if attachment.metadata else None,
    }


async def get_attachment_metadata_by_ids(file_ids: list[str], *, session: AsyncSession) -> dict[str, dict[str, Any]]:
    """Read one validated chat attachment batch on the caller-owned lease."""
    from framework.database.connection import get_database

    if len(file_ids) > MAX_ATTACHMENT_FILE_COUNT:
        raise ValueError(f"Cannot read more than {MAX_ATTACHMENT_FILE_COUNT} chat attachments")
    validated_ids = [_require_attachment_file_id(file_id) for file_id in file_ids]
    db = await get_database()
    attachments = await db.get_attachments_by_ids(validated_ids, session=session)
    return {attachment.id: _attachment_metadata(attachment) for attachment in attachments}


async def get_attachment_content(
    file_id: str,
    tenant: str | None = None,
    *,
    full: bool = False,
    include_vision_image: bool = False,
    source_text: bool = False,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """
    Get full content (metadata + parsed content) for an attachment from S3.

    Args:
        file_id: The attachment file ID
        tenant: Tenant name for S3 bucket scoping (required for S3 access)
        full: Parse the complete original instead of the bounded preview used
            for chat context and document previews.
        include_vision_image: Include transient base64 image content for
            vision model requests. The regular attachment content response
            omits this large payload unless explicitly requested.
        source_text: Preserve original UTF-8 source through the bounded text parser
            instead of format-specific extraction for a code preview.
        metadata: Optional pre-fetched, authorized attachment metadata to
            reuse instead of querying it again.

    Returns:
        Dict with keys: 'metadata' and 'content', plus optional
        'vision_image' when include_vision_image=True for supported image
        attachments. Returns None if not found.
    """
    normalized_file_id = _require_attachment_file_id(file_id)

    resolved_tenant = tenant if tenant is not None else get_tenant_id()
    normalized_tenant = str(resolved_tenant).strip() if isinstance(resolved_tenant, str) else ""
    if not normalized_tenant:
        raise ValueError(f"tenant is required to fetch attachment {normalized_file_id} from S3")

    async with _optional_tenant_context(normalized_tenant):
        resolved_metadata = metadata
        if resolved_metadata is None:
            resolved_metadata = await get_attachment_metadata(normalized_file_id, tenant=normalized_tenant)
        elif resolved_metadata.get("file_id") != normalized_file_id:
            raise ValueError(f"Provided metadata does not match attachment {normalized_file_id}")
        if not resolved_metadata:
            return None

        processing_status = resolved_metadata.get("processing_status", ATTACHMENT_STATUS_READY)
        if processing_status != ATTACHMENT_STATUS_READY:
            return {
                "metadata": resolved_metadata,
                "content": {
                    "text": "",
                    "structured": None,
                    "summary": resolved_metadata.get("processing_error") or "",
                },
            }

        s3_key = resolved_metadata.get("s3_key")

        # Get file from S3 (no local fallback)
        if not s3_key:
            raise ValueError(f"Attachment {normalized_file_id} has no S3 key")

        content_hash = resolved_metadata.get("content_hash")
        if resolved_metadata.get("file_type") == ".pptx" and not isinstance(content_hash, str):
            raise ValueError("PowerPoint attachment is missing its original checksum; re-upload the file")

        try:
            s3_service = get_s3_service(normalized_tenant)

            if resolved_metadata.get("file_type") == ".pptx":
                from framework.attachments.parsers import MAX_TEXT_LENGTH, _truncate_context_text
                from framework.knowledge.sources.slide_deck import load_slide_deck

                deck = await load_slide_deck(normalized_tenant, s3_key, resolved_metadata["content_hash"])
                if deck is not None:
                    text = deck.text
                    content = {
                        "text": text if full else _truncate_context_text(text),
                        "summary": (
                            f"PowerPoint with {len(deck.manifest.slides)} slides; visuals available with view_slides"
                        ),
                        "structured": {"slide_count": len(deck.manifest.slides)},
                    }
                    if not full and len(text) > MAX_TEXT_LENGTH:
                        content["content_preview_truncated"] = True
                    return {
                        "metadata": {**resolved_metadata, "content_preview_truncated": len(text) > MAX_TEXT_LENGTH},
                        "content": content,
                    }

            # Download file from S3 to temp location
            temp_file_path = await s3_service.download_file(s3_key)

            try:
                # Parse the downloaded file
                parser = TextParser() if source_text else get_parser(temp_file_path)
                content = await _parse_attachment(parser, temp_file_path, full=full)
                vision_image = (
                    await _build_vision_image_payload(temp_file_path, resolved_metadata)
                    if include_vision_image
                    else None
                )
            finally:
                # Always clean up temp file, even if parsing fails
                try:
                    os.remove(temp_file_path)
                except OSError:
                    logger.warning(
                        "Failed to clean up temporary attachment file",
                        event="attachment.content.cleanup_failed",
                        exc_info=True,
                    )

            logger.info(
                "Attachment content retrieved from S3",
                event="attachment.content.retrieved",
                data={
                    "include_vision_image": include_vision_image,
                    "vision_image_included": vision_image is not None,
                },
            )

            if _parser_returned_error(content):
                error_message = (
                    "We couldn't extract text from this file. The original remains available by attachment UUID "
                    "and can still be downloaded."
                )
                resolved_metadata = {
                    **resolved_metadata,
                    "processing_status": ATTACHMENT_STATUS_UNAVAILABLE,
                    "processing_error_code": ATTACHMENT_ERROR_PARSE_FAILED,
                    "processing_error": error_message,
                }
                content = {"text": "", "structured": None, "summary": error_message}

            payload = {"metadata": resolved_metadata, "content": content}
            if vision_image is not None:
                payload["vision_image"] = vision_image
            return payload
        except Exception as e:
            logger.error(
                "Attachment content retrieval from S3 failed",
                event="attachment.content.read_failed",
                data={"include_vision_image": include_vision_image},
                exc_info=True,
            )
            raise RuntimeError(f"Failed to read attachment content for {normalized_file_id}") from e


async def fetch_attachment_bytes(file_id: str, tenant: str | None = None) -> bytes:
    """Fetch the raw binary contents of an attachment from S3.

    Used by callers that need the original bytes (DOCX export embedding chart
    PNGs, future direct file relays). Distinct from
    :func:`get_attachment_content`, which re-parses the file into LLM-ready
    text, and from :func:`resolve_file_attachments`, which base64-encodes for
    email/Slack relays.

    Raises:
        ValueError: missing file_id, missing tenant, or attachment has no S3 key.
        FileNotFoundError: attachment metadata not found.
    """
    normalized_file_id = _require_attachment_file_id(file_id)

    resolved_tenant = tenant if tenant is not None else get_tenant_id()
    normalized_tenant = str(resolved_tenant).strip() if isinstance(resolved_tenant, str) else ""
    if not normalized_tenant:
        raise ValueError(f"tenant is required to fetch attachment {normalized_file_id} from S3")

    async with _optional_tenant_context(normalized_tenant):
        metadata = await get_attachment_metadata(normalized_file_id, tenant=normalized_tenant)
        if not metadata:
            raise FileNotFoundError(f"Attachment {normalized_file_id} not found")

        s3_key = metadata.get("s3_key")
        if not s3_key:
            raise ValueError(f"Attachment {normalized_file_id} has no S3 key")

        s3_service = get_s3_service(normalized_tenant)
        content = await s3_service.download_file(s3_key, return_content=True)
        if not isinstance(content, (bytes, bytearray)):
            raise RuntimeError(f"Attachment {normalized_file_id} returned non-bytes content from S3")
        return bytes(content)


async def search_attachment_files(
    query: str = "",
    file_type: str = "",
    file_types: list[str] | None = None,
    size_category: str | None = None,
    conversation_id: str = "",
    agent_id: str = "",
    limit: int = 10,
    offset: int = 0,
    viewer_user_id: str | None = None,
    tenant: str | None = None,
    *,
    session: AsyncSession | None = None,
) -> list[dict[str, Any]]:
    """
    Search attachment files by various criteria.

    Args:
        query: Search query for filename
        file_type: Filter by file type (.pdf, .csv, etc.)
        conversation_id: Filter by conversation
        agent_id: Filter by agent (filtered in metadata)
        limit: Maximum number of results
        tenant: Tenant name for database scoping (optional)

    Returns:
        List of matching attachment metadata
    """
    from framework.database.connection import get_database

    async with _optional_tenant_context(tenant):
        db = await get_database()
        attachments = await db.search_attachments(
            query=query,
            file_type=file_type if file_type else None,
            file_types=file_types,
            size_category=size_category,
            conversation_id=conversation_id if conversation_id else None,
            agent_id=agent_id if agent_id else None,
            viewer_user_id=viewer_user_id,
            scope_partition_key=current_runtime_scope_partition(),
            session=session,
            limit=limit,
            offset=offset,
        )

        return [_attachment_search_result(att) for att in attachments]


async def search_attachment_page(
    *,
    query: str,
    file_type: str,
    conversation_id: str,
    generated: bool | None,
    viewer_user_id: str | None,
    limit: int,
    offset: int,
    tenant: str,
) -> tuple[list[dict[str, Any]], int]:
    """One page of matching attachments and the total match count, in a single database round trip."""
    from framework.database.connection import get_database

    async with _optional_tenant_context(tenant):
        db = await get_database()
        attachments, total = await db.search_attachments_page(
            query=query,
            file_type=file_type or None,
            conversation_id=conversation_id or None,
            generated=generated,
            viewer_user_id=viewer_user_id,
            scope_partition_key=current_runtime_scope_partition(),
            limit=limit,
            offset=offset,
        )
    return [_attachment_search_result(att) for att in attachments], total


def _attachment_search_result(att: Any) -> dict[str, Any]:
    """The public attachment metadata shape of one searched attachment row."""
    metadata = att.metadata or {}
    return {
        "file_id": att.id,
        "original_name": att.filename,
        "file_type": att.file_type,
        "file_size": att.file_size,
        "conversation_id": att.conversation_id,
        "uploaded_at": iso_or_none(att.uploaded_at, assume_utc=True),
        "file_path": att.file_path,
        "agent_id": metadata.get("agent_id"),
        "uploaded_by_user_id": metadata.get("uploaded_by_user_id"),
        "estimated_tokens": metadata.get("estimated_tokens"),
        "summary": metadata.get("summary"),
        "source": metadata.get("source"),
        "processing_status": metadata.get("processing_status", "ready"),
        "processing_error_code": metadata.get("processing_error_code"),
        "processing_error": metadata.get("processing_error"),
        "content_preview_truncated": metadata.get("content_preview_truncated", False),
    }


async def count_attachment_files(
    query: str = "",
    file_type: str = "",
    file_types: list[str] | None = None,
    size_category: str | None = None,
    conversation_id: str = "",
    agent_id: str = "",
    viewer_user_id: str | None = None,
    tenant: str | None = None,
    *,
    session: AsyncSession | None = None,
) -> int:
    """Count attachments using the same search and visibility filters."""
    from framework.database.connection import get_database

    async with _optional_tenant_context(tenant):
        db = await get_database()
        return await db.count_attachments(
            query=query,
            file_type=file_type if file_type else None,
            file_types=file_types,
            size_category=size_category,
            conversation_id=conversation_id if conversation_id else None,
            agent_id=agent_id if agent_id else None,
            viewer_user_id=viewer_user_id,
            scope_partition_key=current_runtime_scope_partition(),
            session=session,
        )


async def _delete_attachment_data(
    file_id: str,
    metadata: dict[str, Any],
    *,
    db: Any,
    tenant: str,
) -> None:
    s3_key = metadata.get("s3_key")
    slide_asset_key = None
    if s3_key and s3_key.lower().endswith(".pptx"):
        from framework.knowledge.sources.slide_deck import asset_key

        content_hash = metadata.get("content_hash")
        if not isinstance(content_hash, str):
            raise ValueError("PowerPoint attachment is missing its original checksum; re-upload the file")
        slide_asset_key = asset_key(s3_key, content_hash)

    file_path = metadata.get("file_path")
    if file_path and Path(file_path).exists():
        try:
            os.remove(file_path)
            logger.debug(f"Deleted local file: {file_path}")
        except OSError as e:
            raise RuntimeError(f"Failed to delete local attachment file for {file_id}") from e

    if s3_key:
        try:
            s3_service = get_s3_service(tenant)
            await s3_service.delete_file(s3_key)
            if slide_asset_key is not None:
                await s3_service.delete_file(slide_asset_key)
            logger.debug(f"Deleted S3 file: {s3_key}")
        except Exception as e:
            raise RuntimeError(f"Failed to delete S3 object for attachment {file_id}") from e

    if not await db.delete_attachment(file_id):
        raise RuntimeError(f"Attachment deletion failed after metadata lookup: {file_id}")


async def delete_attachment(file_id: str, tenant: str | None = None) -> bool:
    """
    Delete an attachment and its metadata from database.

    Args:
        file_id: The attachment file ID
        tenant: Tenant name for S3 bucket scoping (optional)

    Returns:
        True if deleted successfully, False if not found
    """
    from framework.database.connection import get_database

    normalized_file_id = _require_attachment_file_id(file_id)

    resolved_tenant = tenant if tenant is not None else get_tenant_id()
    normalized_tenant = str(resolved_tenant).strip() if isinstance(resolved_tenant, str) else ""
    if not normalized_tenant:
        raise ValueError(f"tenant is required to delete attachment {normalized_file_id}")

    async with _optional_tenant_context(normalized_tenant):
        metadata = await get_attachment_metadata(normalized_file_id, tenant=normalized_tenant)
        if not metadata:
            return False

        db = await get_database()
        await _delete_attachment_data(
            normalized_file_id,
            metadata,
            db=db,
            tenant=normalized_tenant,
        )

    logger.info(f"Deleted attachment: {normalized_file_id}")
    return True


async def cleanup_old_attachments(days: int = 30, tenant: str | None = None) -> int:
    """
    Clean up attachments older than specified days.

    Args:
        days: Delete attachments older than this many days
        tenant: Tenant name for database scoping (optional)

    Returns:
        Number of attachments deleted
    """
    from framework.database.connection import get_database

    if not isinstance(days, int) or days <= 0:
        raise ValueError("days must be a positive integer")

    resolved_tenant = tenant if tenant is not None else get_tenant_id()
    normalized_tenant = str(resolved_tenant).strip() if isinstance(resolved_tenant, str) else ""
    if not normalized_tenant:
        raise ValueError("tenant is required to cleanup attachments")

    async with _optional_tenant_context(normalized_tenant):
        db = await get_database()
        cutoff_date = utc_now_naive() - timedelta(days=days)
        deleted_count = 0
        while attachments := await db.search_attachments(
            uploaded_before=cutoff_date,
            limit=ATTACHMENT_CLEANUP_BATCH_SIZE,
        ):
            for attachment in attachments:
                await _delete_attachment_data(
                    attachment.id,
                    {
                        "file_path": attachment.file_path,
                        "s3_key": (attachment.metadata or {}).get("s3_key"),
                    },
                    db=db,
                    tenant=normalized_tenant,
                )
                deleted_count += 1

    if deleted_count > 0:
        logger.info(f"Cleaned up {deleted_count} old attachments (older than {days} days)")

    return deleted_count


async def link_attachment_to_part(
    file_id: str,
    part_id: str,
    conversation_id: str | None = None,
    tenant: str | None = None,
) -> bool:
    """
    Link an attachment to a conversation part after the part is created.

    Also backfills conversation_id on the attachment when it was uploaded
    without one (universal uploads).
    """
    from framework.database.connection import get_database

    async with _optional_tenant_context(tenant):
        db = await get_database()
        return await db.update_attachment_part(file_id, part_id, conversation_id)
