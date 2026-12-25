import base64
import binascii
from pathlib import Path
from typing import Annotated

from fastapi import Depends, Query, Request, Response
from pydantic import BaseModel

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.endpoints.knowledge_bases import logger, router
from agentflow_core.app.endpoints.knowledge_bases.authorization import (
    KnowledgeBaseIdPath,
    get_authorized_kb_from_database,
)
from agentflow_core.app.endpoints.knowledge_bases.file_metadata import (
    derive_document_file_type,
    derive_document_viewer_media_type,
)
from agentflow_core.app.endpoints.knowledge_bases.response_models import (
    KnowledgeBaseDocumentResponse,
    KnowledgeBaseDocumentViewerLocator,
)
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.citations.document_source import (
    build_knowledge_base_viewer_locator,
    document_viewer_is_addressable,
    resolve_document_source_type,
)
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.scoped_runtime import (
    runtime_denied_managed_file_document_ids,
    runtime_denied_managed_file_names,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal


class KnowledgeBaseDocumentPage(BaseModel):
    items: list[KnowledgeBaseDocumentResponse]
    next_cursor: str | None


@router.get(
    "/{knowledge_base_id}/files",
    response_model=list[KnowledgeBaseDocumentResponse],
    responses=api_error_responses(403, 404, 422),
)
async def list_kb_files(
    request: Request,
    response: Response,
    knowledge_base_id: KnowledgeBaseIdPath,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    after: Annotated[str | None, Query(min_length=1, max_length=1400)] = None,
) -> list[KnowledgeBaseDocumentResponse]:
    """Historical list contract with the continuation in a response header."""
    page = await list_kb_documents(request, knowledge_base_id, current_user, limit, after)
    if page.next_cursor is not None:
        response.headers["X-Next-Cursor"] = page.next_cursor
    return page.items


@router.get("/{knowledge_base_id}/documents", responses=api_error_responses(403, 404, 422))
async def list_kb_documents(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    cursor: Annotated[str | None, Query(min_length=1, max_length=1400)] = None,
) -> KnowledgeBaseDocumentPage:
    """Indexed documents with the sizes recorded at ingestion: the original file's size, or a web page's length."""
    after_document_id = None
    if cursor is not None:
        try:
            after_document_id = base64.b64decode(cursor, altchars=b"-_", validate=True).decode("utf-8")
            if not after_document_id or len(after_document_id) > 255 or after_document_id != after_document_id.strip():
                raise ValueError("Invalid document identifier")
            if base64.urlsafe_b64encode(after_document_id.encode()).decode() != cursor:
                raise ValueError("Noncanonical cursor")
        except (ValueError, UnicodeError, binascii.Error) as exc:
            raise ApiError(
                422, ErrorCode.INVALID_DOCUMENT_CURSOR, "Use the exact next-page cursor returned by this endpoint."
            ) from exc
    kb = await get_authorized_kb_from_database(str(knowledge_base_id), current_user, request=request)
    denied = runtime_denied_managed_file_document_ids(current_user, kb_id=str(kb.id))
    denied.extend(runtime_denied_managed_file_names(current_user))
    documents = await kb.vector_db.list_documents(
        limit=limit + 1, after_document_id=after_document_id, denied_resource_ids=denied
    )
    next_cursor = None
    if len(documents) > limit:
        next_cursor = base64.urlsafe_b64encode(documents[limit - 1]["document_id"].encode()).decode()
    files: list[KnowledgeBaseDocumentResponse] = []
    for doc in documents[:limit]:
        document_id = doc["document_id"]
        filepath = doc["source_file"]
        filename = Path(filepath).name or document_id
        size_bytes = doc["metadata_file_size"] if doc["s3_key"] else doc["content_length"]
        files.append(
            KnowledgeBaseDocumentResponse(
                filename=filename,
                display_name=filename,
                filepath=filepath,
                document_id=document_id,
                viewer_locator=KnowledgeBaseDocumentViewerLocator.model_validate(
                    build_knowledge_base_viewer_locator(str(kb.id), document_id)
                )
                if document_viewer_is_addressable(doc, default_source_type=kb.source_type)
                else None,
                s3_key=doc["s3_key"],
                file_hash=doc["file_hash"],
                chunk_count=doc["chunk_count"],
                size_bytes=size_bytes,
                size_mb=round(size_bytes / (1024 * 1024), 2) if size_bytes is not None else None,
                file_type=derive_document_file_type(filename, doc, default_source_type=kb.source_type),
                media_type=derive_document_viewer_media_type(filename, doc, default_source_type=kb.source_type),
                source_type=resolve_document_source_type(doc, default_source_type=kb.source_type),
                created_at=doc["created_at"].isoformat(),
                last_modified=doc["updated_at"].isoformat(),
            )
        )
    logger.info(f"Returning {len(files)} files for knowledge base '{knowledge_base_id}'")
    return KnowledgeBaseDocumentPage(items=files, next_cursor=next_cursor)
