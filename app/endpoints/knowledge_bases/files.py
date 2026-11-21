from pathlib import Path

from fastapi import Depends, Request

from app.api_errors import api_error_responses
from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.authorization import KnowledgeBaseIdPath, get_authorized_kb_from_database
from app.endpoints.knowledge_bases.file_metadata import derive_document_file_type, derive_document_viewer_media_type
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseDocumentResponse
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.execution.scoped_runtime import runtime_managed_file_is_enabled
from framework.knowledge.document_source import (
    build_knowledge_base_viewer_locator,
    document_viewer_is_addressable,
    resolve_document_source_type,
)


@router.get(
    "/{knowledge_base_id}/files",
    response_model=list[KnowledgeBaseDocumentResponse],
    responses=api_error_responses(403, 404),
)
async def list_kb_files(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> list[KnowledgeBaseDocumentResponse]:
    """Indexed documents with the sizes recorded at ingestion: the original file's size, or a web page's length."""
    kb = await get_authorized_kb_from_database(str(knowledge_base_id), current_user, request=request)
    files: list[KnowledgeBaseDocumentResponse] = []
    for doc in await kb.vector_db.list_documents():
        document_id = doc["document_id"]
        filepath = doc["source_file"]
        filename = Path(filepath).name or document_id
        if not runtime_managed_file_is_enabled(
            current_user, kb_id=str(kb.id), document_id=document_id, resource_name=filename
        ):
            continue
        size_bytes = doc["metadata_file_size"] if doc["s3_key"] else doc["content_length"]
        files.append(
            KnowledgeBaseDocumentResponse(
                filename=filename,
                display_name=filename,
                filepath=filepath,
                document_id=document_id,
                viewer_locator=build_knowledge_base_viewer_locator(str(kb.id), document_id)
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
    return files
