"""Canonical document viewer API for KB documents and uploaded attachments."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from app.endpoints.attachment_access import get_authorized_attachment_metadata
from app.endpoints.knowledge_bases.file_metadata import (
    derive_document_file_type,
    derive_document_media_type,
    get_document_filename,
    resolve_document_source_type,
)
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseDocumentViewerLocator
from app.endpoints.shared import _resolve_agent_db_id, get_agent_by_id
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.attachments import get_attachment_content
from framework.knowledge.kb_document_lookup import (
    KBDocumentReconstructionLimitError,
    lookup_kb_document_reference,
    reconstruct_kb_document_content,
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
    return payload


async def get_knowledge_base_document_view(
    *,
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

    kb = await get_authorized_kb_from_database(normalized_kb_id, current_user)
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
    # Reconstruction is authorized only by the exact document's indexed metadata.
    # A KB-level website default cannot safely classify mixed uploaded documents.
    document_metadata = {
        **(document_ref or {}),
        "source_file": (document_ref or {}).get("source_file") or (document_ref or {}).get("file_path") or viewer_path,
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
        if normalized_document_id and document_ref
        else None
    )
    if (
        document_ref
        and normalized_document_id
        and not s3_key
        and source_type in {"html", "url", "website"}
        and (normalized_file_path is None or viewer_path.startswith(("http://", "https://")))
    ):
        try:
            reconstructed = await reconstruct_kb_document_content(
                kb_id=resolved_kb_id,
                document_id=normalized_document_id,
            )
        except KBDocumentReconstructionLimitError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        if reconstructed is None and not s3_key:
            raise HTTPException(status_code=404, detail=f"Document '{normalized_document_id}' not found")
        if reconstructed is not None:
            content_text = reconstructed["content"]
            return _document_payload(
                filename=_document_display_name(viewer_path, normalized_document_id),
                file_path=viewer_path,
                content=content_text,
                size=len(content_text.encode("utf-8")),
                last_modified=None,
                file_type="HTML",
                media_type="text/plain",
                source_type=source_type,
                document_id=normalized_document_id,
                display_name=_document_display_name(viewer_path, normalized_document_id),
                byte_size=len(content_text.encode("utf-8")),
                viewer_locator=viewer_locator,
            )
    if document_ref and normalized_document_id and not s3_key:
        raise HTTPException(
            status_code=404,
            detail=f"Document '{normalized_document_id}' has no authorized viewer source",
        )
    if not s3_key:
        filename = _document_display_name(viewer_path, normalized_document_id or viewer_path)
        s3_key = f"knowledge_bases/{resolved_kb_id}/{filename}"
    else:
        # The indexed source path is authoritative for the user-facing name.
        # Falling back to the object basename is only needed for legacy rows that
        # have an S3 key but no source path metadata.
        filename = get_document_filename(document_metadata) or Path(s3_key).name

    s3_service = get_s3_service(current_user.tenant_name)
    content_bytes = await s3_service.download_file(s3_key, return_content=True)
    content_text = _decode_utf8(content_bytes)

    size = len(content_bytes)
    last_modified = None
    try:
        s3_metadata = await s3_service.get_file_metadata(s3_key)
        size = int(s3_metadata.get("size", size) or size)
        last_modified = s3_metadata.get("last_modified")
    except (BotoCoreError, ClientError, ConnectionError, TimeoutError, OSError) as e:
        logger.debug(f"Could not get S3 metadata for viewer document {s3_key}: {e}")

    return _document_payload(
        filename=filename,
        file_path=viewer_path,
        content=content_text,
        size=size,
        last_modified=last_modified,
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

    file_content = await get_attachment_content(normalized_file_id, tenant=current_user.tenant_name)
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
    )


@router.get("/viewer", response_model=DocumentViewerResponse, response_model_exclude_none=True)
async def get_document_viewer(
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
