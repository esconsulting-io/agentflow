"""Canonical document viewer API for KB documents and uploaded attachments."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel

from app.endpoints.attachment_access import get_authorized_attachment_metadata
from app.endpoints.download_headers import download_headers
from app.endpoints.knowledge_bases.file_metadata import (
    derive_document_file_type,
    derive_document_media_type,
)
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseDocumentViewerLocator
from app.endpoints.shared import _resolve_agent_db_id
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.attachments import get_attachment_content
from framework.attachments.policy import AttachmentProcessingStatus
from framework.execution.scoped_runtime import runtime_managed_file_is_enabled
from framework.knowledge.kb_original_lookup import KBOriginalReference, lookup_kb_original_reference
from framework.knowledge.kb_source_objects import (
    KBSourceObject,
    KBSourceObjectIntegrityError,
    KBSourceObjectStoreError,
    KBSourceObjectTooLargeError,
    read_kb_source_object,
)
from framework.knowledge.sources.slide_deck import load_slide_deck
from framework.knowledge.upload_staging import MAX_FILE_SIZE
from framework.logging.enhanced_logger import get_logger
from framework.services.agent_catalog_service import get_active_agent_catalog_entry
from framework.services.s3_service import get_s3_service

logger = get_logger()

router = APIRouter(prefix="/documents", tags=["documents"])

DocumentSource = Literal["knowledge_base", "attachment"]


class DocumentViewerResponse(BaseModel):
    """Response shape consumed by the document viewer modal."""

    filename: str | None = None
    file_path: str
    content: str
    size: int | None = None
    last_modified: str | None = None
    file_type: str
    media_type: str | None = None
    source_type: str | None = None
    document_id: str | None = None
    display_name: str | None = None
    byte_size: int | None = None
    viewer_locator: KnowledgeBaseDocumentViewerLocator | None = None
    encoding: Literal["utf-8", "binary"] = "utf-8"
    summary: str | None = None
    processing_status: AttachmentProcessingStatus | None = None
    processing_error_code: str | None = None
    processing_error: str | None = None
    content_preview_truncated: bool = False


def _required_query_value(value: str | None, name: str) -> str:
    validated = _validate_query_value(value, name)
    if validated is None:
        raise HTTPException(status_code=400, detail=f"{name} is required")
    return validated


@router.get("/slide-preview", response_class=Response)
async def get_slide_preview(
    request: Request,
    source: Annotated[DocumentSource, Query(description="PowerPoint document source")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    file_id: Annotated[str | None, Query(description="Attachment UUID")] = None,
    kb_id: Annotated[str | None, Query(description="Knowledge base ID")] = None,
    document_id: Annotated[str | None, Query(description="Retained KB document ID")] = None,
) -> Response:
    """Read the original-bound cached slide PDF without rendering or writing on GET."""
    if source == "attachment":
        metadata = await get_authorized_attachment_metadata(_required_query_value(file_id, "file_id"), current_user)
        filename = metadata["original_name"]
        key = metadata.get("s3_key")
        checksum = metadata.get("content_hash")
    else:
        _, reference = await _authorized_knowledge_base_original(
            request=request, current_user=current_user, kb_id=kb_id, document_id=document_id
        )
        filename = reference.original_filename or reference.source_file
        key = reference.object_key
        checksum = reference.checksum_sha256
    if Path(filename).suffix.lower() != ".pptx":
        raise HTTPException(status_code=415, detail="Slide previews require a PowerPoint (.pptx) original.")
    if not key or not checksum:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "slide_preview_unavailable",
                "message": "Re-upload or rebuild this deck to prepare a preview.",
            },
        )
    try:
        deck = await load_slide_deck(current_user.tenant_name, key, checksum)
    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "slide_preview_unavailable",
                "message": "The slide preview is invalid. Re-upload or rebuild this deck.",
            },
        ) from exc
    except Exception as exc:
        logger.exception("Slide preview storage read failed", event="attachment.slides.preview_read_failed")
        raise HTTPException(
            status_code=503,
            detail={
                "code": "slide_preview_storage_unavailable",
                "message": "File storage is unavailable. Try again shortly or contact an administrator.",
            },
        ) from exc
    if deck is None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "slide_preview_not_ready",
                "message": "The slide preview is not ready yet. Try again shortly or download the original.",
            },
        )
    return Response(
        content=deck.pdf,
        media_type="application/pdf",
        headers=download_headers(Path(filename).stem + ".pdf", "application/pdf", disposition="inline"),
    )


def _optional_query_value(value: str | None, name: str) -> str | None:
    return _validate_query_value(value, name)


def _validate_query_value(value: str | None, name: str) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise HTTPException(status_code=400, detail=f"{name} must be a string")
    if value != value.strip():
        raise HTTPException(status_code=400, detail=f"{name} cannot include leading or trailing whitespace")
    return value


def _serialize_last_modified(value: Any | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime | date):
        return value.isoformat()
    return str(value)


def _decode_utf8(content_bytes: bytes) -> str:
    try:
        return content_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(
            status_code=400, detail="Original file is not valid UTF-8 text. Download the original to view it."
        ) from None


def _document_payload(
    *,
    filename: str | None,
    file_path: str,
    content: str,
    size: int | None,
    last_modified: Any | None,
    file_type: str,
    media_type: str | None = None,
    source_type: str | None = None,
    document_id: str | None = None,
    display_name: str | None = None,
    byte_size: int | None = None,
    viewer_locator: KnowledgeBaseDocumentViewerLocator | None = None,
    summary: str | None = None,
    include_summary: bool = False,
    processing_status: AttachmentProcessingStatus | None = None,
    processing_error_code: str | None = None,
    processing_error: str | None = None,
    content_preview_truncated: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "filename": filename,
        "file_path": file_path,
        "content": content,
        "size": size,
        "last_modified": _serialize_last_modified(last_modified),
        "file_type": file_type,
        "encoding": "utf-8",
    }
    if media_type is not None:
        payload["media_type"] = media_type
    if source_type is not None:
        payload["source_type"] = source_type
    if document_id is not None:
        payload["document_id"] = document_id
    if display_name is not None:
        payload["display_name"] = display_name
    if byte_size is not None:
        payload["byte_size"] = byte_size
    if viewer_locator is not None:
        payload["viewer_locator"] = viewer_locator.model_dump()
    if include_summary or summary is not None:
        payload["summary"] = summary
    if processing_status is not None:
        payload["processing_status"] = processing_status
    if processing_error_code is not None:
        payload["processing_error_code"] = processing_error_code
    if processing_error is not None:
        payload["processing_error"] = processing_error
    if content_preview_truncated:
        payload["content_preview_truncated"] = True
    return payload


async def _authorized_knowledge_base_original(
    *,
    request: Request | None,
    current_user: AuthenticatedPrincipal,
    kb_id: str | None,
    document_id: str | None,
    file_path: str | None = None,
) -> tuple[str, KBOriginalReference]:
    from app.endpoints.knowledge_bases.helpers import get_authorized_kb_from_database

    kb_id = _required_query_value(kb_id, "kb_id")
    document_id = _required_query_value(document_id, "document_id")
    file_path = _optional_query_value(file_path, "file_path")
    kb = await get_authorized_kb_from_database(kb_id, current_user, request=request, management=True)
    reference = await lookup_kb_original_reference(kb_id=kb.id, document_id=document_id)
    if reference is None or (file_path is not None and file_path != reference.source_file):
        raise HTTPException(status_code=404, detail=f"Document '{document_id}' not found")
    for name in (
        reference.source_file,
        reference.original_filename,
        reference.indexed_filename,
        Path(reference.source_file).name if reference.legacy else None,
    ):
        if name is not None and not runtime_managed_file_is_enabled(
            current_user, kb_id=kb.id, document_id=reference.document_id, resource_name=name
        ):
            raise HTTPException(status_code=404, detail=f"Document '{document_id}' not found")
    return kb.id, reference


async def _read_original_bytes(
    *, current_user: AuthenticatedPrincipal, kb_id: str, reference: KBOriginalReference
) -> KBSourceObject:
    try:
        source_object = await read_kb_source_object(
            tenant_id=current_user.tenant_name,
            kb_id=kb_id,
            document_id=reference.document_id,
            s3_key=reference.object_key,
            max_bytes=MAX_FILE_SIZE,
            expected_size_bytes=reference.size_bytes,
            expected_checksum_sha256=reference.checksum_sha256,
            s3_service_factory=get_s3_service,
        )
    except KBSourceObjectTooLargeError as exc:
        raise HTTPException(
            status_code=413,
            detail={
                "code": "kb_source_object_too_large",
                "message": f"Original file exceeds the {MAX_FILE_SIZE // (1024 * 1024)}MB read limit.",
            },
        ) from exc
    except KBSourceObjectIntegrityError as exc:
        logger.error(
            "KB document source object integrity failure",
            event="knowledge_base.source_object_integrity_failure",
            data={"kb_id": kb_id, "document_id": reference.document_id, "reason": exc.reason},
        )
        raise HTTPException(
            status_code=409,
            detail={
                "code": "kb_source_object_unavailable",
                "message": "The document source is unavailable. Refresh or re-ingest the knowledge base.",
            },
        ) from exc
    except KBSourceObjectStoreError as exc:
        logger.error(
            "KB document source object store unavailable",
            event="knowledge_base.source_object_store_unavailable",
            data={"kb_id": kb_id, "document_id": reference.document_id},
        )
        raise HTTPException(
            status_code=503,
            detail={
                "code": "kb_source_store_unavailable",
                "message": "Document storage is temporarily unavailable. Try again later.",
            },
        ) from exc

    return source_object


async def get_knowledge_base_document_view(
    *,
    request: Request | None,
    current_user: AuthenticatedPrincipal,
    kb_id: str | None,
    document_id: str | None = None,
    file_path: str | None = None,
) -> dict[str, Any]:
    """Return text or native-file metadata; the authenticated download route owns original bytes."""
    resolved_kb_id, reference = await _authorized_knowledge_base_original(
        request=request, current_user=current_user, kb_id=kb_id, document_id=document_id, file_path=file_path
    )
    metadata = {"media_type": reference.media_type, "source_type": reference.source_type}
    filename = reference.original_filename
    file_type = derive_document_file_type(filename or reference.source_file, metadata)
    media_type = derive_document_media_type(filename or reference.source_file, metadata)
    is_text = media_type.startswith("text/") or media_type in {"application/json", "application/xml"}
    source_object = (
        await _read_original_bytes(current_user=current_user, kb_id=resolved_kb_id, reference=reference)
        if is_text
        else None
    )
    payload = _document_payload(
        filename=filename,
        file_path=reference.source_file,
        content=_decode_utf8(source_object.content) if source_object is not None else "",
        size=source_object.size if source_object is not None else reference.size_bytes,
        last_modified=source_object.last_modified if source_object is not None else None,
        file_type=file_type,
        media_type=media_type,
        source_type=reference.source_type,
        document_id=reference.document_id,
        display_name=filename,
        byte_size=source_object.size if source_object is not None else reference.size_bytes,
        viewer_locator=KnowledgeBaseDocumentViewerLocator(kb_id=resolved_kb_id, document_id=reference.document_id),
    )
    payload["encoding"] = "utf-8" if is_text else "binary"
    return payload


@router.get("/download")
async def download_knowledge_base_original(
    request: Request,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    source: Annotated[Literal["knowledge_base"], Query(description="Original document source")],
    kb_id: Annotated[str, Query(description="Knowledge base ID")],
    document_id: Annotated[str, Query(description="Retained original document ID")],
) -> Response:
    resolved_kb_id, reference = await _authorized_knowledge_base_original(
        request=request, current_user=current_user, kb_id=kb_id, document_id=document_id
    )
    source_object = await _read_original_bytes(current_user=current_user, kb_id=resolved_kb_id, reference=reference)
    media_type = derive_document_media_type(
        reference.original_filename or reference.source_file,
        {"media_type": reference.media_type, "source_type": reference.source_type},
    )
    return Response(
        content=source_object.content,
        media_type=media_type,
        headers=download_headers(reference.original_filename or "document", media_type, disposition="attachment"),
    )


async def get_attachment_document_view(
    *,
    current_user: AuthenticatedPrincipal,
    file_id: str | None,
    agent_id: str | None = None,
    artifact_id: str | None = None,
    reference_message_id: str | None = None,
) -> dict[str, Any]:
    """Fetch an uploaded attachment through the canonical viewer shape."""
    normalized_file_id = _required_query_value(file_id, "file_id")
    normalized_agent_id = _optional_query_value(agent_id, "agent_id")

    agent_scope_id = None
    if normalized_agent_id:
        agent = await get_active_agent_catalog_entry(normalized_agent_id)
        agent_scope_id = _resolve_agent_db_id(agent, normalized_agent_id)

    normalized_artifact_id = _optional_query_value(artifact_id, "artifact_id")
    if reference_message_id is None:
        metadata = await get_authorized_attachment_metadata(
            normalized_file_id, current_user, artifact_id=normalized_artifact_id
        )
    else:
        metadata = await get_authorized_attachment_metadata(
            normalized_file_id,
            current_user,
            artifact_id=normalized_artifact_id,
            reference_message_id=reference_message_id,
        )

    if agent_scope_id and metadata.get("agent_id") != agent_scope_id:
        raise HTTPException(status_code=403, detail="Attachment belongs to different agent")

    file_content = await get_attachment_content(
        normalized_file_id,
        tenant=current_user.tenant_name,
        metadata=metadata,
        source_text=metadata["file_type"] in {".csv", ".json", ".html", ".htm"},
    )
    if not file_content:
        raise HTTPException(status_code=404, detail=f"Attachment not found: {normalized_file_id}")
    metadata = file_content["metadata"]
    content = file_content["content"]

    return _document_payload(
        filename=metadata["original_name"],
        file_path=f"attachment/{normalized_file_id}",
        content=content["text"],
        size=metadata["file_size"],
        last_modified=metadata["uploaded_at"],
        file_type=metadata["file_type"].replace(".", ""),
        summary=content["summary"],
        include_summary=True,
        processing_status=metadata.get("processing_status", "ready"),
        processing_error_code=metadata.get("processing_error_code"),
        processing_error=metadata.get("processing_error"),
        content_preview_truncated=bool(
            content.get("content_preview_truncated", metadata.get("content_preview_truncated", False))
        ),
    )


@router.get("/viewer", response_model=DocumentViewerResponse, response_model_exclude_none=True)
async def get_document_viewer(
    request: Request,
    source: Annotated[DocumentSource, Query(description="Document source type")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    kb_id: Annotated[str | None, Query(description="Knowledge base ID when source=knowledge_base")] = None,
    document_id: Annotated[
        str | None, Query(description="Knowledge base document ID when source=knowledge_base")
    ] = None,
    file_path: Annotated[
        str | None, Query(description="Knowledge base source file path when source=knowledge_base")
    ] = None,
    file_id: Annotated[str | None, Query(description="Attachment file ID when source=attachment")] = None,
    agent_id: Annotated[str | None, Query(description="Optional agent scope when source=attachment")] = None,
    artifact_id: Annotated[str | None, Query(description="Owning artifact context when source=attachment")] = None,
):
    """Fetch the canonical text or native-file preview metadata for a supported source."""
    if source == "knowledge_base":
        return await get_knowledge_base_document_view(
            request=request,
            current_user=current_user,
            kb_id=kb_id,
            document_id=document_id,
            file_path=file_path,
        )
    return await get_attachment_document_view(
        current_user=current_user,
        file_id=file_id,
        agent_id=agent_id,
        artifact_id=artifact_id,
    )
