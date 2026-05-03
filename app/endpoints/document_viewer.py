"""Canonical document viewer API for KB documents and uploaded attachments."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
import sqlalchemy as sa

from app.endpoints.attachment_access import get_authorized_attachment_metadata
from app.endpoints.shared import get_agent_by_id
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.attachments import get_attachment_content
from framework.database.connection import get_database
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
    encoding: str = "utf-8"
    summary: str | None = None


def _required_query_value(value: str | None, name: str) -> str:
    normalized = _optional_query_value(value)
    if normalized is None:
        raise HTTPException(status_code=400, detail=f"{name} is required")
    return normalized


def _optional_query_value(value: str | None) -> str | None:
    normalized = value.strip() if isinstance(value, str) else ""
    return normalized or None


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


def _file_type(filename: str) -> str:
    suffix = Path(filename).suffix.lstrip(".")
    return suffix.upper() if suffix else "UNKNOWN"


def _document_payload(
    *,
    filename: str,
    file_path: str,
    content: str,
    size: int,
    last_modified: Any | None,
    file_type: str,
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
    if include_summary or summary is not None:
        payload["summary"] = summary
    return payload


async def _kb_document_reference(
    *,
    kb_id: str,
    document_id: str | None,
    file_path: str | None,
) -> dict[str, str] | None:
    """Resolve a KB document reference from indexed document metadata."""
    if not document_id:
        return None

    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT document_id, source_file, s3_key
                FROM kb_documents
                WHERE kb_id = :kb_id AND document_id = :document_id
                ORDER BY chunk_index ASC
                LIMIT 1
                """
            ),
            {"kb_id": kb_id, "document_id": document_id},
        )
        row = result.fetchone()

    if row is None:
        return None

    mapping = row._mapping
    source_file = str(mapping.get("source_file") or file_path or mapping["document_id"])
    s3_key = str(mapping.get("s3_key") or "")
    return {
        "document_id": str(mapping["document_id"]),
        "file_path": source_file,
        "s3_key": s3_key,
    }


async def get_knowledge_base_document_view(
    *,
    current_user: Auth0User,
    kb_id: str | None,
    document_id: str | None = None,
    file_path: str | None = None,
) -> dict[str, Any]:
    """Fetch a knowledge-base document through the canonical viewer shape."""
    from app.endpoints.knowledge_bases.helpers import get_authorized_kb_from_database

    normalized_kb_id = _required_query_value(kb_id, "kb_id")
    normalized_document_id = _optional_query_value(document_id)
    normalized_file_path = _optional_query_value(file_path)
    if normalized_document_id is None and normalized_file_path is None:
        raise HTTPException(status_code=400, detail="document_id or file_path is required")

    kb = await get_authorized_kb_from_database(normalized_kb_id, current_user)
    resolved_kb_id = str(kb.id)

    try:
        document_ref = await _kb_document_reference(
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
        if not s3_key:
            filename = Path(viewer_path).name
            s3_key = f"knowledge_bases/{resolved_kb_id}/{filename}"
        else:
            filename = Path(s3_key).name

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
            file_type=_file_type(filename),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Error fetching knowledge-base document",
            data={
                "kb_id": normalized_kb_id,
                "resolved_kb_id": resolved_kb_id,
                "document_id": normalized_document_id,
                "file_path": normalized_file_path,
                "error": str(e),
            },
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Error fetching document") from e


async def get_attachment_document_view(
    *,
    current_user: Auth0User,
    file_id: str | None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """Fetch an uploaded attachment through the canonical viewer shape."""
    normalized_file_id = _required_query_value(file_id, "file_id")
    normalized_agent_id = _optional_query_value(agent_id)

    try:
        agent_scope_id = None
        if normalized_agent_id:
            agent = await get_agent_by_id(normalized_agent_id)
            agent_scope_id = getattr(agent, "_db_agent_id", None) or normalized_agent_id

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

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            "Error fetching attachment document",
            data={"file_id": normalized_file_id, "agent_id": normalized_agent_id, "error": str(e)},
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to get attachment content") from e


@router.get("/viewer", response_model=DocumentViewerResponse, response_model_exclude_none=True)
async def get_document_viewer(
    source: DocumentSource = Query(..., description="Document source type"),
    current_user: Auth0User = Depends(get_current_user),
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
