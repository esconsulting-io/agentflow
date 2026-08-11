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
from typing import Any
import uuid

import litellm

from config.settings import DEFAULT_AGENT_LLM_MODEL
from framework.attachments.parsers import get_parser
from framework.context.tool_context import get_tenant_id
from framework.llm.litellm_errors import is_litellm_exception
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import FileType
from framework.services.s3_service import get_s3_service
from framework.utils.datetime_utils import utc_now_naive
from framework.vision.image_utils import (
    determine_detail_level,
    encode_image_to_base64,
    get_image_mime_type,
    validate_image_file,
)
from framework.vision.types import VISION_FILE_TYPES

logger = get_logger()

# Configuration constants
MAX_FILE_SIZE = 5 * 1024 * 1024  # 5MB
MAX_CONTEXT_TOKENS = 50_000  # Reasonable context limit
ATTACHMENT_EXCERPT_MAX_CHARS = 280


def build_attachment_excerpt(text: str) -> tuple[str, bool]:
    """Return normalized hover-card text within the public response bound."""
    normalized = " ".join(str(text or "").split())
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


def _build_vision_image_payload(file_path: str, metadata: dict[str, Any]) -> dict[str, str] | None:
    """Build a transient vision image payload while the downloaded file still exists."""
    if not _is_vision_attachment_metadata(metadata):
        return None
    if not validate_image_file(file_path):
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
    except Exception:
        file_id = metadata.get("file_id")
        logger.error(f"DB metadata insert failed for {file_id}; deleting orphaned S3 object {s3_key}")
        try:
            await s3_service.delete_file(s3_key)
        except (ValueError, TypeError, RuntimeError):
            logger.warning(f"Failed to clean up S3 object {s3_key} after DB failure", exc_info=True)
        raise


async def count_attachment_tokens(text: str, model: str = "gpt-5.4") -> int:
    """
    Count parsed attachment text tokens with LiteLLM's local tokenizer.

    This is a preflight context-budget guard, not provider usage from a model
    call. ``litellm.token_counter`` is CPU-bound and runs on text up to
    ``MAX_TEXT_LENGTH`` chars, so it is offloaded to a worker thread to keep the
    request event loop responsive.
    """
    target_model = model or DEFAULT_AGENT_LLM_MODEL
    try:
        return await asyncio.to_thread(litellm.token_counter, model=target_model, text=text)
    except Exception as e:
        if is_litellm_exception(e):
            raise
        raise RuntimeError(f"Token counting failed for model '{target_model}': {e}") from e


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

    # Validate file size
    file_size = os.path.getsize(file_path)
    if file_size > MAX_FILE_SIZE:
        raise ValueError(f"File too large: {file_size / 1024 / 1024:.1f}MB (max: {MAX_FILE_SIZE / 1024 / 1024}MB)")

    # Detect file type
    ext = Path(original_filename).suffix.lower()
    if not FileType.is_supported(ext):
        raise ValueError(f"Unsupported file type: {ext}")

    file_type = FileType(ext)

    try:
        # Parse file using appropriate parser. Chart-PNG uploads are storage-only
        # — they exist solely so the DOCX export pipeline can re-embed the
        # browser-rendered chart. Skip the vision-LLM call (the agent already
        # has the chart spec in markdown).
        if source == "chart_png":
            from framework.attachments.parsers import ImageParser

            if not isinstance(get_parser(file_path), ImageParser):
                raise ValueError(f"chart_png source requires an image upload, got {file_type.value}")
            parsed_content = ImageParser().parse_metadata_only(file_path, original_filename)
        else:
            parser = get_parser(file_path)
            parsed_content = await parser.parse(file_path)

        # Count parsed text before storing so oversized attachments cannot
        # later blow the chat context budget. The persisted API field remains
        # ``estimated_tokens`` because final prompt usage depends on future
        # model/context assembly.
        token_count = await count_attachment_tokens(parsed_content["text"])
        if token_count > MAX_CONTEXT_TOKENS:
            raise ValueError(f"File content too large: {token_count:,} tokens (max: {MAX_CONTEXT_TOKENS:,})")

        # Generate unique file ID
        file_id = str(uuid.uuid4())

        # Upload to S3 (required for attachment retrieval)
        s3_service = get_s3_service(normalized_tenant)
        s3_key = await _upload_to_attachment_s3(
            s3_service,
            file_path,
            file_id=file_id,
            agent_id=agent_id,
            conversation_id=conversation_id,
            original_filename=original_filename,
        )

        logger.info(f"Uploaded file to S3: {s3_key}")

        text_excerpt, text_excerpt_truncated = build_attachment_excerpt(parsed_content["text"])

        # Create file metadata
        metadata = {
            "file_id": file_id,
            "original_name": original_filename,
            "file_type": file_type.value,
            "file_size": file_size,
            "agent_id": agent_id,
            "conversation_id": conversation_id,
            "uploaded_by_user_id": uploaded_by_user_id,
            "uploaded_at": datetime.now(timezone.utc).isoformat(),
            "estimated_tokens": token_count,
            "summary": parsed_content["summary"],
            "text_excerpt": text_excerpt,
            "text_excerpt_truncated": text_excerpt_truncated,
            "file_path": file_path,
            "s3_key": s3_key,  # Store S3 key if available
            "source": source,
            "source_metadata": source_metadata,
        }

        await _save_metadata_or_rollback_s3(
            metadata,
            s3_service=s3_service,
            s3_key=s3_key,
            tenant=normalized_tenant,
        )

        logger.info(
            f"Ingested file: {original_filename} ({file_type.value}) "
            f"-> {token_count:,} tokens for {agent_id}/{conversation_id}"
        )

        return {"file_id": file_id, "metadata": metadata, "content": parsed_content}

    except Exception as e:
        logger.error(f"Error ingesting file {original_filename}: {e}")
        raise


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
            metadata={
                "agent_id": metadata.get("agent_id"),
                "conversation_id": metadata.get("conversation_id"),
                "uploaded_by_user_id": metadata.get("uploaded_by_user_id"),
                "estimated_tokens": metadata.get("estimated_tokens"),
                "summary": metadata.get("summary"),
                "text_excerpt": metadata.get("text_excerpt"),
                "text_excerpt_truncated": metadata.get("text_excerpt_truncated"),
                "s3_key": metadata.get("s3_key"),
                "source": metadata.get("source"),
                "source_metadata": metadata.get("source_metadata"),
                "content_hash": metadata.get("content_hash"),
            },
            uploaded_at=uploaded_at,
        )

        await db.create_attachment(attachment_data)
    logger.debug(f"Saved attachment {metadata['file_id']} to database")


async def find_existing_attachment_by_hash(
    conversation_id: str,
    source: str,
    content_hash: str,
    tenant: str,
) -> dict[str, Any] | None:
    """Return an existing attachment row with matching ``(source, content_hash)``.

    Used by :func:`ingest_bytes` to short-circuit re-uploads of identical bytes
    within the same conversation. Returns the compact ``{file_id, name, size,
    content_type}`` shape so callers can drop straight into a draft attachment.

    A small per-conversation scan is sufficient — drafts typically carry under
    ten attachments and the conversation-id column is indexed. Returns ``None``
    when no row matches.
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
        rows = await db.search_attachments(conversation_id=conversation_id, limit=1000)

        for row in rows:
            row_meta = row.metadata or {}
            if row_meta.get("source") != normalized_source:
                continue
            if row_meta.get("content_hash") != normalized_hash:
                continue
            if not row.content_type:
                # Dedup matches rely on ingest_bytes-written rows, which always
                # persist content_type — a missing value means the row was
                # written through a path that shouldn't be reachable here.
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
    ``(conversation_id, source)`` resolve to the same ``file_id`` via a sha256
    dedup lookup. This keeps draft revisions (re-materialize the same artifact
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
    size_limit = max_size_bytes or MAX_FILE_SIZE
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

        # Convert to dict format expected by callers
        return {
            "file_id": attachment.id,
            "original_name": attachment.filename,
            "file_type": attachment.file_type,
            "file_size": attachment.file_size,
            "content_type": attachment.content_type,
            "conversation_id": attachment.conversation_id,
            "metadata": attachment.metadata or {},
            "uploaded_at": attachment.uploaded_at.isoformat() if attachment.uploaded_at else None,
            "file_path": attachment.file_path,
            "agent_id": attachment.metadata.get("agent_id") if attachment.metadata else None,
            "uploaded_by_user_id": attachment.metadata.get("uploaded_by_user_id") if attachment.metadata else None,
            "estimated_tokens": attachment.metadata.get("estimated_tokens") if attachment.metadata else None,
            "summary": attachment.metadata.get("summary") if attachment.metadata else None,
            "text_excerpt": attachment.metadata.get("text_excerpt") if attachment.metadata else None,
            "text_excerpt_truncated": (
                attachment.metadata.get("text_excerpt_truncated") if attachment.metadata else None
            ),
            "s3_key": attachment.metadata.get("s3_key") if attachment.metadata else None,
            "source": attachment.metadata.get("source") if attachment.metadata else None,
        }


async def get_attachment_content(
    file_id: str,
    tenant: str | None = None,
    *,
    include_vision_image: bool = False,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """
    Get full content (metadata + parsed content) for an attachment from S3.

    Args:
        file_id: The attachment file ID
        tenant: Tenant name for S3 bucket scoping (required for S3 access)
        include_vision_image: Include transient base64 image content for
            vision model requests. The regular attachment content response
            omits this large payload unless explicitly requested.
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

        s3_key = resolved_metadata.get("s3_key")

        # Get file from S3 (no local fallback)
        if not s3_key:
            raise ValueError(f"Attachment {normalized_file_id} has no S3 key")

        try:
            s3_service = get_s3_service(normalized_tenant)

            # Download file from S3 to temp location
            temp_file_path = await s3_service.download_file(s3_key)

            try:
                # Parse the downloaded file
                parser = get_parser(temp_file_path)
                content = await parser.parse(temp_file_path)
                vision_image = (
                    _build_vision_image_payload(temp_file_path, resolved_metadata) if include_vision_image else None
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
    conversation_id: str = "",
    agent_id: str = "",
    limit: int = 10,
    tenant: str | None = None,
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
            conversation_id=conversation_id if conversation_id else None,
            limit=limit,
        )

        # Convert to dict format and optionally filter by agent_id (stored in metadata)
        results = []
        for att in attachments:
            att_agent_id = att.metadata.get("agent_id") if att.metadata else None

            # Skip if agent_id filter is provided and doesn't match
            if agent_id and att_agent_id != agent_id:
                continue

            results.append(
                {
                    "file_id": att.id,
                    "original_name": att.filename,
                    "file_type": att.file_type,
                    "file_size": att.file_size,
                    "conversation_id": att.conversation_id,
                    "uploaded_at": att.uploaded_at.isoformat() if att.uploaded_at else None,
                    "file_path": att.file_path,
                    "agent_id": att_agent_id,
                    "uploaded_by_user_id": att.metadata.get("uploaded_by_user_id") if att.metadata else None,
                    "estimated_tokens": att.metadata.get("estimated_tokens") if att.metadata else None,
                    "summary": att.metadata.get("summary") if att.metadata else None,
                }
            )

        return results[:limit]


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

        # Delete local file if it exists
        file_path = metadata.get("file_path")
        if file_path and Path(file_path).exists():
            try:
                os.remove(file_path)
                logger.debug(f"Deleted local file: {file_path}")
            except OSError as e:
                raise RuntimeError(f"Failed to delete local attachment file for {normalized_file_id}") from e

        # Delete from S3 when key exists
        s3_key = metadata.get("s3_key")
        if s3_key:
            try:
                s3_service = get_s3_service(normalized_tenant)
                await s3_service.delete_file(s3_key)
                logger.debug(f"Deleted S3 file: {s3_key}")
            except Exception as e:
                raise RuntimeError(f"Failed to delete S3 object for attachment {normalized_file_id}") from e

        # Delete from database
        db = await get_database()
        deleted = await db.delete_attachment(normalized_file_id)
        if not deleted:
            raise RuntimeError(f"Attachment deletion failed after metadata lookup: {normalized_file_id}")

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
        # Use naive datetime for comparison with DB (TIMESTAMP WITHOUT TIME ZONE)
        cutoff_date = utc_now_naive() - timedelta(days=days)

        # Get all attachments and filter by date
        # Note: In production, this should be a database query with date filter
        all_attachments = await db.search_attachments(limit=10000)

        to_delete = []
        for att in all_attachments:
            if not hasattr(att, "id"):
                raise ValueError("Invalid attachment row: missing id")
            if not hasattr(att, "uploaded_at"):
                raise ValueError(f"Invalid attachment row: missing uploaded_at for {att.id}")
            if att.uploaded_at and att.uploaded_at < cutoff_date:
                to_delete.append(att.id)

        deleted_count = 0
        for file_id in to_delete:
            if await delete_attachment(file_id, tenant=normalized_tenant):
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
