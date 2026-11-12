import asyncio
from typing import Any

from fastapi import Depends, HTTPException, Request  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import (
    KnowledgeBaseIdPath,
    get_authorized_kb_from_database,
    prepare_knowledge_base_scope_access,
    resolve_history_for_rewrite,
    selected_knowledge_base_operation_scope,
)
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseSearchResponse
from app.endpoints.knowledge_bases.serialization import document_to_chunk, search_documents_payload
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from app.schemas.knowledge_bases import KBSearchRequest, MultiKBSearchRequest
from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.budget.context import budget_context_scope
from framework.knowledge.exceptions import SearchError
from framework.knowledge.multi_kb_search import search_multiple_kbs
from framework.knowledge.search_contract import build_search_contract_metadata, score_kind_for_search


@router.post(
    "/{knowledge_base_id}/search",
    response_model=KnowledgeBaseSearchResponse,
    summary="Search Knowledge Base",
    description="Search a specific knowledge base using various search methods and parameters",
    response_description="Search results with documents, metadata, and search statistics",
    responses={
        200: {
            "description": "Search completed successfully",
            "content": {
                "application/json": {
                    "example": {
                        "documents": [
                            {
                                "id": ("123e4567-e89b-12d3-a456-426614174000:123e4567-e89b-12d3-a456-426614174000:0:0"),
                                "content": "Example document content...",
                                "metadata": {
                                    "source_file": "example.pdf",
                                    "chunk_index": 0,
                                    "score_kind": "rrf",
                                },
                                "score": 0.0328,
                                "score_kind": "rrf",
                                "citation_id": (
                                    "123e4567-e89b-12d3-a456-426614174000:123e4567-e89b-12d3-a456-426614174000:0:0"
                                ),
                            }
                        ],
                        "total_results": 5,
                        "search_metadata": {
                            "query": "example search",
                            "search_type": "hybrid",
                            "limit": 10,
                            "similarity_threshold": 0.1,
                            "score_kind": "rrf",
                            "threshold_applied_to": "semantic_branch",
                            "explanation": (
                                "Fused rank (RRF); the similarity threshold gates only the semantic branch, "
                                "so lexical matches can still appear."
                            ),
                        },
                    }
                }
            },
        },
        400: {"description": "Invalid search parameters"},
        404: {"description": "Knowledge base not found"},
        422: {"description": "Validation error in request data"},
        500: {"description": "Internal server error during search"},
    },
)
async def search_knowledge_base(
    http_request: Request,
    search_request: KBSearchRequest,
    knowledge_base_id: KnowledgeBaseIdPath,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> dict[str, Any]:
    """
    Search a knowledge base for relevant documents.

    This endpoint provides comprehensive search capabilities including:
    - **Semantic search**: Uses embeddings to find semantically similar content
    - **Keyword search**: Uses lexical full-text ranking for exact term matching
    - **Hybrid search**: Combines semantic and keyword search for best results
    - **Advanced features**: Query rewriting, HyDE, surrounding chunks, and more

    Search results are ranked by relevance and can be filtered using metadata
    with metadata filters for precise control over returned documents.
    """
    _, current_user = await selected_knowledge_base_operation_scope(http_request, current_user)
    kb = await get_authorized_kb_from_database(str(knowledge_base_id), current_user, request=http_request)

    history_for_rewrite = await resolve_history_for_rewrite(
        conversation_id=search_request.conversation_id,
        enable_query_rewrite=bool(search_request.enable_query_rewrite),
        user_id=current_user.user_id,
    )
    try:
        params = search_request.to_search_params(conversation_history=history_for_rewrite)
        with budget_context_scope(current_user.runtime_budget_context):
            search_results = await kb.search(query=params.query, params=params)
    except (TypeError, ValueError) as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except SearchError as e:
        status_code = 504 if "timeout" in e.message.lower() else 500
        raise HTTPException(status_code=status_code, detail=e.message) from e

    score_kind = score_kind_for_search(search_request.search_type)
    documents = search_documents_payload(
        search_results,
        kb_id=kb.id,
        score_kind=score_kind,
        default_source_type=getattr(kb, "source_type", None),
    )
    return {
        # Search results as UI-friendly chunks.
        "documents": documents,
        "total_results": len(documents),
        "search_metadata": build_search_contract_metadata(
            query=search_request.query,
            search_type=search_request.search_type,
            limit=search_request.limit,
            similarity_threshold=search_request.similarity_threshold,
            knowledge_bases_searched=[kb.name],
        ),
    }


@router.post(
    "/search",
    response_model=KnowledgeBaseSearchResponse,
    summary="Search Multiple Knowledge Bases",
    description="Search across multiple knowledge bases and return a single ranked result set",
)
async def search_multiple_knowledge_bases(
    http_request: Request,
    search_request: MultiKBSearchRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> dict[str, Any]:
    """Search across multiple knowledge bases and return ranked results."""
    if len(search_request.kb_ids) == 1:
        return await search_knowledge_base(
            http_request,
            search_request,
            knowledge_base_id=search_request.kb_ids[0],
            current_user=current_user,
        )

    _, current_user = await selected_knowledge_base_operation_scope(http_request, current_user)

    # Prime shared scope state before concurrent loads so one request performs
    # one effective-config lookup rather than racing one lookup per KB.
    await prepare_knowledge_base_scope_access(http_request, current_user)

    # Load all requested KBs concurrently (bounded to avoid exhausting the DB pool)
    sem = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)

    async def _load(kb_id: str):
        async with sem:
            return await get_authorized_kb_from_database(kb_id, current_user, request=http_request)

    kb_results = await asyncio.gather(
        *(_load(kb_id) for kb_id in search_request.kb_ids),
        return_exceptions=True,
    )
    knowledge_bases = []
    for kb_id, result in zip(search_request.kb_ids, kb_results, strict=True):
        if isinstance(result, Exception):
            if isinstance(result, HTTPException) and result.status_code == 404:
                logger.warning(f"KB '{kb_id}' not found, skipping")
            else:
                raise result
        else:
            knowledge_bases.append(result)

    if not knowledge_bases:
        raise HTTPException(status_code=404, detail="No valid knowledge bases found")

    per_kb_limit = search_request.per_kb_limit or search_request.limit
    history_for_rewrite = await resolve_history_for_rewrite(
        conversation_id=search_request.conversation_id,
        enable_query_rewrite=bool(search_request.enable_query_rewrite),
        user_id=current_user.user_id,
    )

    try:
        params = search_request.to_search_params(conversation_history=history_for_rewrite)
        with budget_context_scope(current_user.runtime_budget_context):
            result = await search_multiple_kbs(
                knowledge_bases=knowledge_bases,
                params=params,
                limit=search_request.limit,
                per_kb_limit=per_kb_limit,
            )
    except (TypeError, ValueError) as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    # Convert results to API format (results -> documents)
    # The shared utility returns "results", API expects "documents"
    source_type_by_kb_id = {str(kb.id): getattr(kb, "source_type", None) for kb in knowledge_bases}
    documents = [
        document_to_chunk(
            item.get("chunk", {}),
            kb_id=item.get("kb_id") or item.get("chunk", {}).get("kb_id"),
            score_kind="rrf",
            default_source_type=source_type_by_kb_id.get(
                str(item.get("kb_id") or item.get("chunk", {}).get("kb_id") or "")
            ),
        )
        for item in result.get("results", [])
    ]

    return {
        "documents": documents,
        "total_results": len(documents),
        "search_metadata": {
            **result["search_metadata"],
            "per_kb_limit": per_kb_limit,
            "fusion_method": "reciprocal_rank_fusion",
        },
    }
