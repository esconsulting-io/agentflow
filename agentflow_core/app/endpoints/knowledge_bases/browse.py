from typing import Annotated

from fastapi import Depends, Query, Request

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.endpoints.knowledge_bases import logger, router
from agentflow_core.app.endpoints.knowledge_bases.authorization import (
    KnowledgeBaseIdPath,
    get_authorized_kb_from_database,
)
from agentflow_core.app.endpoints.knowledge_bases.response_models import KnowledgeBaseContentPage
from agentflow_core.app.endpoints.knowledge_bases.serialization import document_to_chunk
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.scoped_runtime import (
    runtime_denied_managed_file_document_ids,
    runtime_denied_managed_file_names,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.listing_cursor import decode_keyset_cursor, encode_keyset_cursor, listing_context

_ORDER = "source_file:asc,chunk_index:asc,id:asc"


@router.get(
    "/{knowledge_base_id}/content",
    response_model=KnowledgeBaseContentPage,
    responses=api_error_responses(400, 403, 404),
)
async def browse_kb_content(
    request: Request,
    knowledge_base_id: KnowledgeBaseIdPath,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    page: Annotated[int, Query(ge=1, le=1, description="Deprecated; use cursor-based pagination.")] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    source_file: Annotated[str | None, Query()] = None,
    cursor: Annotated[
        str | None, Query(min_length=1, max_length=2048, description="next_cursor of the previous page")
    ] = None,
) -> KnowledgeBaseContentPage:
    kb = await get_authorized_kb_from_database(str(knowledge_base_id), current_user, request=request)

    denied_resource_ids = list(
        dict.fromkeys(
            runtime_denied_managed_file_document_ids(current_user, kb_id=str(kb.id))
            + runtime_denied_managed_file_names(current_user)
        )
    )
    context = listing_context(
        listing="knowledge_base_content",
        tenant=current_user.tenant_name,
        caller=current_user.user_id,
        kb_id=str(kb.id),
        source_file=source_file,
        denied=sorted(denied_resource_ids),
    )
    after_chunk_id = None
    if cursor is not None:
        try:
            after_chunk_id = decode_keyset_cursor(cursor, context=context, order=_ORDER, fields=("id",))["id"]
        except ValueError as exc:
            raise ApiError(
                400, ErrorCode.INVALID_LISTING_CURSOR, "Use the exact next_cursor returned for this listing."
            ) from exc
    limit = page_size  # One extra row below says whether another page follows; the page itself is read in SQL.
    total_count, documents = await kb.vector_db.fetch_chunk_page(
        limit=limit + 1,
        after_chunk_id=after_chunk_id,
        source_file=source_file,
        denied_resource_ids=denied_resource_ids,
    )
    next_cursor = None
    if len(documents) > limit:
        documents = documents[:limit]
        next_cursor = encode_keyset_cursor({"id": documents[-1].id}, context=context, order=_ORDER)
    total_pages = (total_count + page_size - 1) // page_size
    logger.info(f"Returning {len(documents)} chunks of content for knowledge base '{knowledge_base_id}'")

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
            "page_size": page_size,
            "total_pages": total_pages,
            "has_next": next_cursor is not None,
            "has_previous": cursor is not None,
            "next_cursor": next_cursor,
            "filter": {"source_file": source_file},
        }
    )
