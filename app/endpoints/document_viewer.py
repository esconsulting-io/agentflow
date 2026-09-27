"""Canonical document viewer API for KB documents and uploaded attachments."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from app.endpoints.attachment_access import get_authorized_attachment_metadata
from app.endpoints.knowledge_bases.file_metadata import (
    derive_document_file_type,
    derive_document_media_type,
    get_document_filename,
)
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseDocumentViewerLocator
from app.endpoints.shared import _resolve_agent_db_id, get_agent_by_id
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.attachments import get_attachment_content
from framework.attachments.policy import AttachmentProcessingStatus
from framework.execution.scoped_runtime import runtime_managed_file_is_enabled
from framework.knowledge.document_source import resolve_document_source_type
from framework.knowledge.kb_document_lookup import lookup_kb_document_reference
from framework.knowledge.kb_source_objects import (
    KBSourceObjectIntegrityError,
    KBSourceObjectStoreError,
    read_kb_source_object,
)
from framework.logging.enhanced_logger import get_logger
from framework.services.s3_service import get_s3_service

logger = get_logger()

router = APIRouter(prefix="/documents", tags=["documents"])

DocumentSource = Literal["knowledge_base", "attachment"]


class DocumentViewerResponse(BaseModel):
    """Response shape consumed by the document viewer modal."""

    filename: str
    file_path: str
    content: str
    size: int
    last_modified: str | None = None
    file_type: str
    media_type: str | None = None
    source_type: str | None = None
    document_id: str | None = None
    display_name: str | None = None
    byte_size: int | None = None
    viewer_locator: KnowledgeBaseDocumentViewerLocator | None = None
    encoding: str = "utf-8"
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
        raise HTTPException(status_code=400, detail="Binary files not supported in viewer") from None


def _document_display_name(file_path: str, document_id: str) -> str:
    """Return the canonical KB display name used by files and detail responses."""
    return get_document_filename({"source_file": file_path, "document_id": document_id})


def _document_payload(
    *,
    filename: str,
    file_path: str,
    content: str,
    size: int,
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


async def get_knowledge_base_document_view(
    *,
    request: Request | None = None,
    current_user: AuthenticatedPrincipal,
    kb_id: str | None,
    document_id: str | None = None,
    file_path: str | None = None,
) -> dict[str, Any]:
    """Fetch a knowledge-base document through the canonical viewer shape."""
    from app.endpoints.knowledge_bases.helpers import get_authorized_kb_from_database

    normalized_kb_id = _required_query_value(kb_id, "kb_id")
    normalized_document_id = _optional_query_value(document_id, "document_id")
    normalized_file_path = _optional_query_value(file_path, "file_path")
    if normalized_document_id is None and normalized_file_path is None:
        raise HTTPException(status_code=400, detail="document_id or file_path is required")

    if request is None:
        # Direct unit callers install a narrow authorization double. Production
        # entry points always provide the HTTP request; the real helper has a
        # required ``request=`` keyword and therefore fails closed if a new
        # non-HTTP caller forgets to make its scope decision explicit.
        kb = await get_authorized_kb_from_database(normalized_kb_id, current_user)
    else:
        kb = await get_authorized_kb_from_database(normalized_kb_id, current_user, request=request)
    resolved_kb_id = str(kb.id)

    document_ref = await lookup_kb_document_reference(
        kb_id=resolved_kb_id,
        document_id=normalized_document_id,
        file_path=normalized_file_path,
    )
    if normalized_document_id and document_ref is None and normalized_file_path is None:
        raise HTTPException(status_code=404, detail=f"Document '{normalized_document_id}' not found")

    viewer_path = normalized_file_path or normalized_document_id or ""
    s3_key = ""
    if document_ref:
        viewer_path = document_ref["file_path"]
        s3_key = document_ref["s3_key"]
    if not document_ref:
        raise HTTPException(
            status_code=404,
            detail=f"Document '{normalized_document_id or viewer_path}' has no authorized viewer source",
        )

    if not runtime_managed_file_is_enabled(
        current_user,
        kb_id=resolved_kb_id,
        document_id=document_ref["document_id"],
        resource_name=str(document_ref.get("source_file") or document_ref.get("file_path") or viewer_path),
    ):
        raise HTTPException(status_code=404, detail=f"Document '{normalized_document_id or viewer_path}' not found")

    document_metadata = {
        **document_ref,
        "source_file": document_ref.get("source_file") or document_ref.get("file_path") or viewer_path,
    }
    source_type = resolve_document_source_type(
        document_metadata,
        default_source_type=getattr(kb, "source_type", None),
    )
    viewer_locator = (
        KnowledgeBaseDocumentViewerLocator(
            kb_id=resolved_kb_id,
            document_id=normalized_document_id,
        )
        if normalized_document_id
        else None
    )
    # The indexed source path is authoritative for the user-facing name.
    filename = get_document_filename(document_metadata) or Path(s3_key).name

    try:
        source_object = await read_kb_source_object(
            tenant_id=current_user.tenant_name,
            kb_id=resolved_kb_id,
            document_id=document_ref["document_id"],
            s3_key=document_ref["s3_key"],
            s3_service_factory=get_s3_service,
        )
    except KBSourceObjectIntegrityError as exc:
        logger.error(
            "KB document source object integrity failure",
            event="knowledge_base.source_object_integrity_failure",
            data={"kb_id": resolved_kb_id, "document_id": document_ref["document_id"], "reason": exc.reason},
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
            data={"kb_id": resolved_kb_id, "document_id": document_ref["document_id"]},
        )
        raise HTTPException(
            status_code=503,
            detail={
                "code": "kb_source_store_unavailable",
                "message": "Document storage is temporarily unavailable. Try again later.",
            },
        ) from exc

    content_text = _decode_utf8(source_object.content)
    size = source_object.size

    return _document_payload(
        filename=filename,
        file_path=viewer_path,
        content=content_text,
        size=size,
        last_modified=source_object.last_modified,
        file_type=derive_document_file_type(filename, document_metadata, default_source_type=source_type),
        media_type=derive_document_media_type(filename, document_metadata, default_source_type=source_type),
        source_type=source_type,
        document_id=normalized_document_id,
        display_name=filename,
        byte_size=size,
        viewer_locator=viewer_locator,
    )


async def get_attachment_document_view(
    *,
    current_user: AuthenticatedPrincipal,
    file_id: str | None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """Fetch an uploaded attachment through the canonical viewer shape."""
    normalized_file_id = _required_query_value(file_id, "file_id")
    normalized_agent_id = _optional_query_value(agent_id, "agent_id")

    agent_scope_id = None
    if normalized_agent_id:
        agent = await get_agent_by_id(normalized_agent_id)
        agent_scope_id = _resolve_agent_db_id(agent, normalized_agent_id)

    metadata = await get_authorized_attachment_metadata(normalized_file_id, current_user)

    if agent_scope_id and metadata.get("agent_id") != agent_scope_id:
        raise HTTPException(status_code=403, detail="Attachment belongs to different agent")

    file_content = await get_attachment_content(
        normalized_file_id,
        tenant=current_user.tenant_name,
        metadata=metadata,
    )
    if not file_content:
        raise HTTPException(status_code=404, detail=f"Attachment not found: {normalized_file_id}")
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
        content_preview_truncated=bool(metadata.get("content_preview_truncated", False)),
    )


@router.get("/viewer", response_model=DocumentViewerResponse, response_model_exclude_none=True)
async def get_document_viewer(
    request: Request,
    source: DocumentSource = Query(..., description="Document source type"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    kb_id: str | None = Query(None, description="Knowledge base ID when source=knowledge_base"),
    document_id: str | None = Query(None, description="Knowledge base document ID when source=knowledge_base"),
    file_path: str | None = Query(None, description="Knowledge base source file path when source=knowledge_base"),
    file_id: str | None = Query(None, description="Attachment file ID when source=attachment"),
    agent_id: str | None = Query(None, description="Optional agent scope when source=attachment"),
):
    """Fetch text content for any supported document viewer source."""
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
    )
