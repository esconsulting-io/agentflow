"""Attachment ingestion, metadata persistence, content reads, search, and deletion.

Ingestion stores the original in S3, records a ``processing`` row, parses the original once and stores the extracted
text next to it (``extracted_text``), token-counts the preview, then records the terminal processing state. Reads
return the stored extraction. Metadata lives in the tenant ``attachments`` table.
"""

import asyncio
import contextlib
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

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
)
from agentflow_core.attachments import slide_deck_queue
from agentflow_core.attachments.extracted_text import (
    METADATA_ONLY_IMAGE_SOURCES,
    StoredExtraction,
    extract_attachment_text,
    extracted_text_key,
    load_extraction,
    store_extraction,
)
from agentflow_core.attachments.parsers import (
    MAX_TEXT_LENGTH,
    AttachmentParseError,
    TextParser,
    truncate_context_text,
)
from agentflow_core.context.tool_context import get_tenant_id
from agentflow_core.database import connection
from agentflow_core.database.attachment_store import AttachmentStore
from agentflow_core.database.base import AttachmentData
from agentflow_core.execution.runtime_partition import current_runtime_scope_partition
from agentflow_core.image_formats import MAX_IMAGE_SIZE, VISION_FILE_TYPES
from agentflow_core.knowledge.sources.slide_deck import asset_key, load_slide_deck
from agentflow_core.knowledge.upload_staging import resolve_path_under_root
from agentflow_core.llm.litellm_errors import is_litellm_exception
from agentflow_core.llm.usage_helpers import count_local_tokens
from agentflow_core.models.enums import FileType
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.storage.s3_service import get_s3_service
from agentflow_core.utils.datetime_utils import as_utc_aware, iso_or_none, utc_now_aware
from agentflow_core.utils.file_digest import file_sha256

logger = get_logger()

ATTACHMENT_EXCERPT_MAX_CHARS = 280
# Model whose local tokenizer estimates parsed attachment text for prompt budgeting.
_TOKEN_COUNT_MODEL = "gpt-5.4"

# A run of the characters ``str.split()`` separates on the complement of. For
# ``str`` patterns ``\s`` is exactly ``str.isspace()``, so collapsing these
# runs is the same normalization ``" ".join(text.split())`` performs.
_EXCERPT_WORD = re.compile(r"\S+")

_PATH_SEPARATORS = re.compile(r"[/\\]")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
# One path component; most filesystems cap it at 255 bytes.
_MAX_TEMP_NAME_BYTES = 255
_MAX_TEMP_SUFFIX_BYTES = 16
_FALLBACK_TEMP_NAME = "attachment"


def attachment_temp_path(temp_dir: str, filename: str) -> Path:
    """The staging path for ``filename`` inside the fresh, single-file ``temp_dir``.

    Only the name's last segment is used, with control characters replaced and over-long names shortened, and the
    result is resolved and checked to stay inside ``temp_dir``. The extension survives because parsers and the S3
    content type read it from the path. Callers keep the original name for display and metadata.
    """
    name = _CONTROL_CHARS.sub("_", _PATH_SEPARATORS.split(filename)[-1]).strip()
    if name in {"", ".", ".."}:
        name = _FALLBACK_TEMP_NAME
    if len(name.encode()) > _MAX_TEMP_NAME_BYTES:
        suffix = Path(name).suffix
        if len(suffix.encode()) > _MAX_TEMP_SUFFIX_BYTES:
            suffix = ""
        stem = name[: len(name) - len(suffix)] if suffix else name
        stem_budget = _MAX_TEMP_NAME_BYTES - len(suffix.encode())
        name = stem.encode()[:stem_budget].decode(errors="ignore") + suffix
    return resolve_path_under_root(Path(temp_dir), name, detail="Attachment filename cannot escape its temp directory")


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
        async with connection.tenant_context(tenant):
            yield
    else:
        yield


def _require_tenant(tenant: str | None, *, action: str) -> str:
    """Return the explicit tenant, or the request-context tenant when none is passed, or raise."""
    resolved_tenant = tenant if tenant is not None else get_tenant_id()
    normalized_tenant = resolved_tenant.strip() if isinstance(resolved_tenant, str) else ""
    if not normalized_tenant:
        raise ValueError(f"tenant is required to {action}")
    return normalized_tenant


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
            logger.warning("Attachment commit state is unknown", event="attachment.commit_state_unknown", exc_info=True)
            persisted = True
        if persisted is None:
            try:
                await s3_service.delete_file(s3_key)
            except Exception:  # noqa: BLE001 - cleanup must not mask cancellation
                logger.warning(
                    f"Failed to clean up S3 object {s3_key} after cancelled DB write",
                    event="attachment.ingest.s3_cleanup_after_cancel_failed",
                    exc_info=True,
                )
        raise
    except BaseException as exc:  # noqa: BLE001 - cleanup must run before cancellation propagates
        file_id = metadata.get("file_id")
        exc.add_note(f"Attachment metadata insert failed for {file_id}; deleting orphaned S3 object {s3_key}")
        try:
            await s3_service.delete_file(s3_key)
        except Exception:  # noqa: BLE001 - cleanup must not mask the primary DB failure
            logger.warning(
                f"Failed to clean up S3 object {s3_key} after DB failure",
                event="attachment.ingest.s3_cleanup_failed",
                exc_info=True,
            )
        raise


class AttachmentTokenCountError(RuntimeError):
    """The local tokenizer failed for a reason other than a LiteLLM error."""


async def count_attachment_tokens(text: str) -> int:
    """
    Count parsed attachment text tokens with LiteLLM's local tokenizer.

    This is a preflight context-budget guard, not provider usage from a model
    call. ``litellm.token_counter`` is CPU-bound, so it is offloaded to a worker
    thread to keep the request event loop responsive.
    """
    try:
        return await asyncio.to_thread(count_local_tokens, model=_TOKEN_COUNT_MODEL, text=text)
    except Exception as e:  # noqa: BLE001 - preserve provider exception classification
        if is_litellm_exception(e):
            raise
        raise AttachmentTokenCountError(f"Token counting failed for model '{_TOKEN_COUNT_MODEL}': {e}") from e


def _conservative_attachment_token_estimate(text: str) -> int:
    """Return a safe upper bound when local token counting is unavailable."""
    return max(1, len(text.encode("utf-8")))


async def _count_tokens_or_estimate(file_id: str, parsed_text: Any) -> int:
    """Count parsed text with the local tokenizer; a tokenizer outage falls back to a conservative estimate."""
    try:
        return await count_attachment_tokens(parsed_text)
    except Exception as token_error:  # noqa: BLE001 - preserve parsed content on tokenizer outages
        is_token_count_failure = isinstance(token_error, AttachmentTokenCountError) or is_litellm_exception(token_error)
        if not is_token_count_failure or not isinstance(parsed_text, str):
            raise
        token_count = _conservative_attachment_token_estimate(parsed_text)
        logger.warning(
            f"Attachment token counting failed for {file_id}; using a conservative character estimate",
            event="attachment.ingest.token_count_fallback",
            data={"error_type": type(token_error).__name__},
        )
        return token_count


def _vision_processing_state(
    source: str | None, file_type: FileType, file_size: int
) -> tuple[str, str | None, str | None]:
    """The parsed file's ``(processing_status, error_code, error)``: an image over the vision limit is unavailable."""
    processing_status = ATTACHMENT_STATUS_READY
    processing_error_code = None
    processing_error = None
    if (
        source not in METADATA_ONLY_IMAGE_SOURCES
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
    return processing_status, processing_error_code, processing_error


async def _mark_cancelled_ingest_unavailable(base_metadata: dict[str, Any], *, file_id: str, tenant: str) -> None:
    """Best-effort: record that processing was cancelled; a failure is logged so cancellation stays the outcome."""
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
            tenant=tenant,
        )
    except Exception:  # noqa: BLE001 - cancellation must remain the primary outcome
        logger.error(
            f"Could not mark cancelled attachment {file_id} unavailable",
            event="attachment.ingest.cancellation_recovery_failed",
            exc_info=True,
        )


def _parse_unavailable_metadata(
    base_metadata: dict[str, Any], *, file_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The metadata and response content of a stored original whose parsing failed."""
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
    return metadata, response_content


async def _persist_processed_metadata(
    metadata: dict[str, Any], base_metadata: dict[str, Any], *, file_id: str, tenant: str
) -> None:
    """Write the processed metadata; on failure mark the file unavailable (best-effort), then re-raise."""
    # Persistence is deliberately outside the parser exception boundary. A DB
    # failure is a failed upload, but the original row and S3 object already
    # exist. Make a best-effort terminal state visible before returning the
    # persistence error so a transient second write does not strand the file as
    # permanently processing.
    try:
        await update_attachment_metadata(metadata, tenant=tenant)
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
            await update_attachment_metadata(recovery_metadata, tenant=tenant)
        except Exception:
            logger.error(
                f"Could not mark attachment {file_id} unavailable after metadata persistence failed",
                event="attachment.ingest.recovery_failed",
                exc_info=True,
            )
        raise


async def _queue_slide_deck(file_id: str, *, tenant: str, user_id: str | None) -> None:
    """Queue slide asset preparation for a ready PPTX; a failure is logged, never raised."""

    try:
        await slide_deck_queue.enqueue_slide_deck(file_id, tenant=tenant, user_id=user_id)
    except Exception:  # noqa: BLE001 - native evidence remains usable; explicit view_file can prepare a cold deck
        logger.exception("Slide asset preparation could not be queued", event="attachment.slides.queue_failed")


async def _validated_upload(file_path: str, original_filename: str) -> tuple[int, FileType]:
    """The upload's size and file type; a missing, oversized or unsupported file raises ``ValueError``."""
    # Validate file exists
    if not await asyncio.to_thread(os.path.exists, file_path):
        raise ValueError(f"File not found: {file_path}")

    # Validate file size before allocating parser/S3 work. This is the one
    # upload rejection boundary; parsed-content limits are represented on the
    # persisted attachment instead of rejecting the original.
    file_size = await asyncio.to_thread(os.path.getsize, file_path)
    if file_size > MAX_ATTACHMENT_FILE_SIZE_BYTES:
        raise ValueError(
            f"File too large: {file_size / 1024 / 1024:.1f}MB (max: {MAX_ATTACHMENT_FILE_SIZE_BYTES / 1024 / 1024}MB)"
        )

    # Detect file type
    ext = Path(original_filename).suffix.lower()
    if not FileType.is_supported(ext):
        raise ValueError(f"Unsupported file type: {ext}")

    file_type = FileType(ext)
    return file_size, file_type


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

    file_size, file_type = await _validated_upload(file_path, original_filename)

    content_hash = await asyncio.to_thread(file_sha256, file_path)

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
        # The one parse of this original; every later read returns the stored extraction.
        extraction = await store_extraction(
            s3_service,
            await extract_attachment_text(
                file_path,
                original_key=s3_key,
                original_sha256=content_hash,
                file_name=original_filename,
                source=source,
            ),
        )
        parsed_content = extraction.preview_content()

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
            token_count = await _count_tokens_or_estimate(file_id, parsed_text)
        text_excerpt, text_excerpt_truncated = build_attachment_excerpt(parsed_content["text"])
        processing_status, processing_error_code, processing_error = _vision_processing_state(
            source, file_type, file_size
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
        await _mark_cancelled_ingest_unavailable(base_metadata, file_id=file_id, tenant=normalized_tenant)
        raise
    except Exception:  # noqa: BLE001 - preserve the original for every parser failure
        logger.warning("Attachment parsing failed", event="attachment.parse_failed", exc_info=True)
        metadata, response_content = _parse_unavailable_metadata(base_metadata, file_id=file_id)

    await _persist_processed_metadata(metadata, base_metadata, file_id=file_id, tenant=normalized_tenant)

    if metadata.get("processing_status") == ATTACHMENT_STATUS_READY:
        logger.info(
            f"Ingested file: {original_filename} ({file_type.value}) "
            f"-> {metadata['estimated_tokens']:,} tokens for {agent_id}/{conversation_id}"
        )

    if file_type == FileType.PPTX and metadata.get("processing_status") == ATTACHMENT_STATUS_READY:
        await _queue_slide_deck(file_id, tenant=normalized_tenant, user_id=uploaded_by_user_id)

    return {"file_id": file_id, "metadata": metadata, "content": response_content}


async def save_attachment_metadata(metadata: dict[str, Any], tenant: str | None = None) -> None:
    """Save metadata for a single attachment to database."""

    async with _optional_tenant_context(tenant):
        db = await connection.get_database()

        uploaded_at = metadata.get("uploaded_at")
        if isinstance(uploaded_at, str):
            uploaded_at = as_utc_aware(datetime.fromisoformat(uploaded_at))
        elif uploaded_at is None:
            uploaded_at = utc_now_aware()
        elif isinstance(uploaded_at, datetime):
            uploaded_at = as_utc_aware(uploaded_at)

        attachment_data = AttachmentData(
            id=metadata["file_id"],
            conversation_id=metadata["conversation_id"],
            part_id=None,
            filename=metadata["original_name"],
            file_type=metadata["file_type"],
            file_size=metadata["file_size"],
            content_type=metadata.get("content_type"),
            metadata=_attachment_extra_metadata(metadata),
            uploaded_at=uploaded_at,
        )

        await AttachmentStore(db).create_attachment(attachment_data)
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

    async with _optional_tenant_context(tenant):
        db = await connection.get_database()
        updated = await AttachmentStore(db).update_attachment_metadata(
            metadata["file_id"], _attachment_extra_metadata(metadata)
        )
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

    Used by :func:`ingest_bytes`, which validates every argument, to short-circuit
    re-uploads of the same file within the same conversation. The name and type
    are part of a file's identity: identical bytes saved under another name are a
    different file. Returns the compact ``{file_id, name, size, content_type}``
    shape so callers can drop straight into a draft attachment.

    The database applies the exact metadata filters before the result limit so
    duplicate detection is not dependent on how many attachments the
    conversation already contains.
    """

    async with _optional_tenant_context(tenant):
        db = await connection.get_database()
        rows = await AttachmentStore(db).search_attachments(
            conversation_id=conversation_id,
            source=source,
            content_hash=content_hash,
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

    temp_dir = tempfile.mkdtemp(prefix="agentflow_save_as_file_")
    try:
        temp_path = str(attachment_temp_path(temp_dir, cleaned_filename))
        await asyncio.to_thread(Path(temp_path).write_bytes, content_bytes)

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
        shutil.rmtree(temp_dir, ignore_errors=True)


async def get_attachment_metadata(file_id: str, tenant: str | None = None) -> dict[str, Any] | None:
    """Get metadata for a specific attachment from database."""

    file_id = _require_attachment_file_id(file_id)
    async with _optional_tenant_context(tenant):
        db = await connection.get_database()
        attachment = await AttachmentStore(db).get_attachment(file_id)

        if not attachment:
            return None

        return _attachment_metadata(attachment)


def _attachment_metadata(attachment: AttachmentData) -> dict[str, Any]:
    """The attachment metadata shape of one attachment row."""
    extra = attachment.metadata or {}
    return {
        "file_id": attachment.id,
        "original_name": attachment.filename,
        "file_type": attachment.file_type,
        "file_size": attachment.file_size,
        "content_hash": extra.get("content_hash"),
        "content_type": attachment.content_type,
        "conversation_id": attachment.conversation_id,
        "metadata": extra,
        "uploaded_at": iso_or_none(attachment.uploaded_at, assume_utc=True),
        "agent_id": extra.get("agent_id"),
        "uploaded_by_user_id": extra.get("uploaded_by_user_id"),
        "estimated_tokens": extra.get("estimated_tokens"),
        "summary": extra.get("summary"),
        "text_excerpt": extra.get("text_excerpt"),
        "text_excerpt_truncated": extra.get("text_excerpt_truncated"),
        "content_preview_truncated": extra.get("content_preview_truncated", False),
        "s3_key": extra.get("s3_key"),
        "source": extra.get("source"),
        "processing_status": extra.get("processing_status", ATTACHMENT_STATUS_READY),
        "processing_error_code": extra.get("processing_error_code"),
        "processing_error": extra.get("processing_error"),
    }


async def get_attachment_metadata_by_ids(file_ids: list[str], *, session: AsyncSession) -> dict[str, dict[str, Any]]:
    """Read one validated chat attachment batch on the caller-owned lease."""

    if len(file_ids) > MAX_ATTACHMENT_FILE_COUNT:
        raise ValueError(f"Cannot read more than {MAX_ATTACHMENT_FILE_COUNT} chat attachments")
    validated_ids = [_require_attachment_file_id(file_id) for file_id in file_ids]
    db = await connection.get_database()
    attachments = await AttachmentStore(db).get_attachments_by_ids(validated_ids, session=session)
    return {attachment.id: _attachment_metadata(attachment) for attachment in attachments}


async def get_attachment_content(
    file_id: str,
    tenant: str | None = None,
    *,
    full: bool = False,
    source_text: bool = False,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """
    Get an attachment's metadata and its stored extracted text.

    Args:
        file_id: The attachment file ID
        tenant: Tenant name for S3 bucket scoping (required for S3 access)
        full: Return the complete extracted text instead of the bounded preview
            used for chat context and document previews.
        source_text: Return the original's bounded UTF-8 source instead of its
            extracted text, for a code preview.
        metadata: Optional pre-fetched, authorized attachment metadata to
            reuse instead of querying it again.

    Returns:
        Dict with keys 'metadata' and 'content'; None if not found.
    """
    normalized_file_id = _require_attachment_file_id(file_id)
    normalized_tenant = _require_tenant(tenant, action=f"fetch attachment {normalized_file_id} from S3")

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
        if not s3_key:
            raise ValueError(f"Attachment {normalized_file_id} has no S3 key")

        content_hash = resolved_metadata.get("content_hash")
        if resolved_metadata.get("file_type") == ".pptx" and not isinstance(content_hash, str):
            raise ValueError("PowerPoint attachment is missing its original checksum; re-upload the file")

        try:
            if resolved_metadata.get("file_type") == ".pptx":
                deck = await load_slide_deck(normalized_tenant, s3_key, resolved_metadata["content_hash"])
                if deck is not None:
                    text = deck.text
                    content = {
                        "text": text if full else truncate_context_text(text),
                        "summary": (
                            f"PowerPoint with {len(deck.manifest.slides)} slides; visuals available with view_file"
                        ),
                        "structured": {"slide_count": len(deck.manifest.slides)},
                    }
                    if not full and len(text) > MAX_TEXT_LENGTH:
                        content["content_preview_truncated"] = True
                    return {
                        "metadata": {**resolved_metadata, "content_preview_truncated": len(text) > MAX_TEXT_LENGTH},
                        "content": content,
                    }

            if source_text:
                content = await _read_source_text(normalized_tenant, s3_key)
            else:
                extraction = await _stored_extraction(normalized_tenant, resolved_metadata)
                content = extraction.full_content() if full else extraction.preview_content()

            logger.info("Attachment content retrieved", event="attachment.content.retrieved")
            return {"metadata": resolved_metadata, "content": content}
        except AttachmentParseError:
            error_message = (
                "We couldn't extract text from this file. The original remains available by attachment UUID "
                "and can still be downloaded."
            )
            unavailable = {
                "processing_status": ATTACHMENT_STATUS_UNAVAILABLE,
                "processing_error_code": ATTACHMENT_ERROR_PARSE_FAILED,
                "processing_error": error_message,
            }
            if not source_text:
                await _merge_attachment_metadata(normalized_file_id, unavailable)
            logger.warning(
                "Attachment text could not be extracted on read",
                event="attachment.content.parse_unavailable",
                data={"source_text": source_text},
                exc_info=True,
            )
            return {
                "metadata": {**resolved_metadata, **unavailable},
                "content": {"text": "", "structured": None, "summary": error_message},
            }
        except Exception as e:
            logger.error(
                "Attachment content retrieval from S3 failed",
                event="attachment.content.read_failed",
                exc_info=True,
            )
            raise RuntimeError(f"Failed to read attachment content for {normalized_file_id}") from e


async def _stored_extraction(tenant: str, metadata: dict[str, Any]) -> StoredExtraction:
    """Return an attachment's stored extraction, extracting and storing it once for a row ingested before it existed.

    A row from before stored text may also lack its checksum; the first read records it so later reads find the
    stored object without downloading the original.
    """
    s3_key = metadata["s3_key"]
    content_hash = metadata["content_hash"]
    s3_service = get_s3_service(tenant)
    if content_hash is not None:
        stored = await load_extraction(s3_service, s3_key, content_hash)
        if stored is not None:
            return stored

    temp_file_path = await s3_service.download_file(s3_key)
    try:
        original_sha256 = await asyncio.to_thread(file_sha256, temp_file_path)
        if content_hash is not None and original_sha256 != content_hash:
            raise ValueError("Attachment original does not match its recorded checksum")
        stored = None if content_hash is not None else await load_extraction(s3_service, s3_key, original_sha256)
        if stored is None:
            stored = await store_extraction(
                s3_service,
                await extract_attachment_text(
                    temp_file_path,
                    original_key=s3_key,
                    original_sha256=original_sha256,
                    file_name=metadata["original_name"],
                    source=metadata["source"],
                ),
            )
    finally:
        _remove_temp_file(temp_file_path)

    if content_hash is None:
        await record_attachment_content_hash(metadata["file_id"], original_sha256)
    logger.info(
        "Stored extracted text for an attachment ingested before stored text",
        event="attachment.content.extracted_on_first_read",
        data={"checksum_recorded": content_hash is None},
    )
    return stored


async def _read_source_text(tenant: str, s3_key: str) -> dict[str, Any]:
    """The bounded UTF-8 source of an original, for the viewer's code preview; this reads bytes and extracts nothing."""
    temp_file_path = await get_s3_service(tenant).download_file(s3_key)
    try:
        return await TextParser().parse(temp_file_path)
    finally:
        _remove_temp_file(temp_file_path)


def _remove_temp_file(temp_file_path: str) -> None:
    try:
        os.remove(temp_file_path)
    except OSError:
        logger.warning(
            "Failed to clean up temporary attachment file",
            event="attachment.content.cleanup_failed",
            exc_info=True,
        )


async def record_attachment_content_hash(file_id: str, content_hash: str) -> None:
    """Record the checksum of an attachment row that predates checksums, from its downloaded original."""
    await _merge_attachment_metadata(_require_attachment_file_id(file_id), {"content_hash": content_hash})


async def _merge_attachment_metadata(file_id: str, patch: dict[str, Any]) -> None:
    """Set the given metadata keys on an attachment row, leaving its other keys as they are."""

    db = await connection.get_database()
    if not await AttachmentStore(db).merge_attachment_metadata(file_id, patch):
        raise RuntimeError(f"Attachment metadata row not found or has no metadata: {file_id}")


async def fetch_attachment_bytes(file_id: str, tenant: str | None = None) -> bytes:
    """Fetch the raw binary contents of an attachment from S3.

    Used by callers that need the original bytes (DOCX export embedding chart
    PNGs, future direct file relays). Distinct from
    :func:`get_attachment_content`, which returns the stored extracted
    text, and from :func:`resolve_file_attachments`, which base64-encodes for
    email/Slack relays.

    Raises:
        ValueError: missing file_id, missing tenant, or attachment has no S3 key.
        FileNotFoundError: attachment metadata not found.
    """
    normalized_file_id = _require_attachment_file_id(file_id)
    normalized_tenant = _require_tenant(tenant, action=f"fetch attachment {normalized_file_id} from S3")

    async with _optional_tenant_context(normalized_tenant):
        metadata = await get_attachment_metadata(normalized_file_id, tenant=normalized_tenant)
        if not metadata:
            raise FileNotFoundError(f"Attachment {normalized_file_id} not found")
        return await download_attachment_bytes(metadata, tenant=normalized_tenant)


async def download_attachment_bytes(metadata: dict[str, Any], *, tenant: str) -> bytes:
    """Download the original bytes of an attachment whose metadata the caller already read; no database read."""
    file_id = metadata["file_id"]
    s3_key = metadata.get("s3_key")
    if not s3_key:
        raise ValueError(f"Attachment {file_id} has no S3 key")
    content = await get_s3_service(tenant).download_file(s3_key, return_content=True)
    if not isinstance(content, (bytes, bytearray)):
        raise RuntimeError(f"Attachment {file_id} returned non-bytes content from S3")
    return bytes(content)


async def search_attachment_files(
    query: str = "",
    file_type: str = "",
    file_types: list[str] | None = None,
    size_category: str | None = None,
    conversation_id: str = "",
    agent_id: str = "",
    limit: int = 10,
    after: tuple[datetime, str] | None = None,
    viewer_user_id: str | None = None,
    tenant: str | None = None,
    *,
    legacy_offset: int = 0,
    session: AsyncSession | None = None,
) -> list[dict[str, Any]]:
    """
    Search attachment files by various criteria.

    ``legacy_offset`` serves an old client's ``offset`` page until the release after ES-1039.

    Args:
        query: Search query for filename
        file_type: Filter by file type (.pdf, .csv, etc.)
        conversation_id: Filter by conversation
        agent_id: Filter by agent (filtered in metadata)
        limit: Maximum number of results
        after: The ``(uploaded_at, file_id)`` of the last row already returned; results are newest first
        tenant: Tenant name for database scoping (optional)

    Returns:
        List of matching attachment metadata
    """

    async with _optional_tenant_context(tenant):
        db = await connection.get_database()
        attachments = await AttachmentStore(db).search_attachments(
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
            after=after,
            legacy_offset=legacy_offset,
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
    after: tuple[datetime, str] | None,
    tenant: str,
) -> tuple[list[dict[str, Any]], int]:
    """One page of matching attachments' metadata and the total match count, in a single database round trip."""

    async with _optional_tenant_context(tenant):
        db = await connection.get_database()
        attachments, total = await AttachmentStore(db).search_attachments_page(
            query=query,
            file_type=file_type or None,
            conversation_id=conversation_id or None,
            generated=generated,
            viewer_user_id=viewer_user_id,
            scope_partition_key=current_runtime_scope_partition(),
            limit=limit,
            after=after,
        )
    return [_attachment_metadata(att) for att in attachments], total


# The public subset of the attachment metadata shape returned by attachment search.
_ATTACHMENT_SEARCH_RESULT_KEYS = (
    "file_id",
    "original_name",
    "file_type",
    "file_size",
    "conversation_id",
    "uploaded_at",
    "agent_id",
    "uploaded_by_user_id",
    "estimated_tokens",
    "summary",
    "source",
    "processing_status",
    "processing_error_code",
    "processing_error",
    "content_preview_truncated",
)


def _attachment_search_result(attachment: AttachmentData) -> dict[str, Any]:
    """The public attachment metadata shape of one searched attachment row."""
    metadata = _attachment_metadata(attachment)
    return {key: metadata[key] for key in _ATTACHMENT_SEARCH_RESULT_KEYS}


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

    async with _optional_tenant_context(tenant):
        db = await connection.get_database()
        return await AttachmentStore(db).count_attachments(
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
    content_hash = metadata.get("content_hash")
    derived_keys: list[str] = []
    if s3_key and s3_key.lower().endswith(".pptx"):
        if not isinstance(content_hash, str):
            raise ValueError("PowerPoint attachment is missing its original checksum; re-upload the file")
        derived_keys.append(asset_key(s3_key, content_hash))
    if s3_key and content_hash is not None:
        derived_keys.append(extracted_text_key(s3_key, content_hash))

    if s3_key:
        try:
            s3_service = get_s3_service(tenant)
            await s3_service.delete_file(s3_key)
            for derived_key in derived_keys:
                await s3_service.delete_file(derived_key)
            logger.debug(f"Deleted S3 file: {s3_key}")
        except Exception as e:
            raise RuntimeError(f"Failed to delete S3 object for attachment {file_id}") from e

    if not await AttachmentStore(db).delete_attachment(file_id):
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

    normalized_file_id = _require_attachment_file_id(file_id)
    normalized_tenant = _require_tenant(tenant, action=f"delete attachment {normalized_file_id}")

    async with _optional_tenant_context(normalized_tenant):
        metadata = await get_attachment_metadata(normalized_file_id, tenant=normalized_tenant)
        if not metadata:
            return False

        db = await connection.get_database()
        await _delete_attachment_data(
            normalized_file_id,
            metadata,
            db=db,
            tenant=normalized_tenant,
        )

    logger.info(f"Deleted attachment: {normalized_file_id}")
    return True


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

    async with _optional_tenant_context(tenant):
        db = await connection.get_database()
        return await AttachmentStore(db).update_attachment_part(file_id, part_id, conversation_id)
