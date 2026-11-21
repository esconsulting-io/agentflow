from typing import Annotated

from fastapi import Depends, Query, Request  # type: ignore

from app.api_errors import api_error_responses
from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.authorization import KnowledgeBaseIdPath, get_authorized_kb_from_database
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseContentPage
from app.endpoints.knowledge_bases.serialization import document_to_chunk
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.execution.scoped_runtime import (
    runtime_denied_managed_file_document_ids,
    runtime_denied_managed_file_names,
)


@router.get(
    "/{knowledge_base_id}/content", response_model=KnowledgeBaseContentPage, responses=api_error_responses(403, 404)
)
async def browse_kb_content(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    source_file: Annotated[str | None, Query()] = None,
) -> KnowledgeBaseContentPage:
    kb = await get_authorized_kb_from_database(str(knowledge_base_id), current_user, request=request)

    denied_resource_ids = list(
        dict.fromkeys(
            runtime_denied_managed_file_document_ids(current_user, kb_id=str(kb.id))
            + runtime_denied_managed_file_names(current_user)
        )
    )
    total_count, documents = await kb.vector_db.fetch_chunk_page(
        page=page,
        page_size=page_size,
        source_file=source_file,
        denied_resource_ids=denied_resource_ids,
    )
    total_pages = (total_count + page_size - 1) // page_size
    logger.info(f"Returning page {page} of content for knowledge base '{knowledge_base_id}'")

    chunks_list = [
        document_to_chunk(
            chunk,
            kb_id=str(kb.id),
            default_source_type=kb.source_type,
        )
        for chunk in documents
    ]

    return KnowledgeBaseContentPage.model_validate(
        {
            "chunks": chunks_list,
            "total_chunks": total_count,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
            "has_next": page < total_pages,
            "has_previous": page > 1,
            "filter": {"source_file": source_file},
        }
    )
