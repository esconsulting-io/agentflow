from typing import Any

import asyncio

from fastapi import Depends, HTTPException, Path  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.models import KBSearchRequest, MultiKBSearchRequest
from app.endpoints.knowledge_bases.serialization import search_documents_payload
from framework.middleware.auth0_middleware import Auth0User, get_optional_user
from app.endpoints.knowledge_bases.helpers import get_kb_from_database
from framework.knowledge.search_config import get_search_defaults


@router.post(
    "/{id}/search",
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
                                "id": "doc_123",
                                "content": "Example document content...",
                                "metadata": {
                                    "filename": "example.pdf",
                                    "page": 1,
                                    "score": 0.95,
                                },
                            }
                        ],
                        "total_results": 5,
                        "search_metadata": {
                            "query": "example search",
                            "search_type": "hybrid",
                            "kb_name": "Example KB",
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
    search_request: KBSearchRequest,
    id: str = Path(..., description="UUID of the knowledge base to search"),
    current_user: Auth0User | None = Depends(get_optional_user),
) -> dict[str, Any]:
    """
    Search a knowledge base for relevant documents.

    This endpoint provides comprehensive search capabilities including:
    - **Semantic search**: Uses embeddings to find semantically similar content
    - **Keyword search**: Uses BM25 algorithm for exact term matching
    - **Hybrid search**: Combines semantic and keyword search for best results
    - **Advanced features**: Query rewriting, HyDE, surrounding chunks, and more

    Search results are ranked by relevance and can be filtered using metadata
    or SQL-style filters for precise control over returned documents.
    """
    # Get KB from database and ensure it's initialized
    kb = await get_kb_from_database(id)
    
    if not kb._initialized:
        try:
            await kb.initialize()
        except Exception as e:
            logger.error(f"Failed to initialize KB '{kb.name}' for search: {e}")
            raise HTTPException(status_code=500, detail=f"Failed to initialize knowledge base: {str(e)}")

    # Search directly using the KB's search method
    try:
        search_results = await kb.search(
            query=search_request.query,
            limit=search_request.limit,
            search_type=search_request.search_type,
            similarity_threshold=search_request.similarity_threshold,
            enable_query_rewrite=search_request.enable_query_rewrite,
            enable_query_expansion=search_request.enable_query_expansion,
            enable_hyde=search_request.enable_hyde,
            enable_surrounding_chunks=search_request.enable_surrounding_chunks,
            neighboring_chunks_count=search_request.neighboring_chunks_count,
            enable_mmr=search_request.enable_mmr,
            mmr_lambda=search_request.mmr_lambda,
            metadata_filters=search_request.metadata_filters,
            filters_sql=search_request.filters_sql,
            alpha=search_request.alpha,
            rrf_k=search_request.rrf_k,
            freshness_boost=search_request.freshness_boost,
            freshness_half_life_days=search_request.freshness_half_life_days,
            title_alpha=search_request.title_alpha,
            field_alphas=search_request.field_alphas,
            rerank=search_request.rerank,
            reranker_model=search_request.reranker_model,
        )
    except (TypeError, ValueError) as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Search failed for KB '{kb.name}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Search failed: {str(e)}")

    documents, results = search_documents_payload(search_results)
    return {
        # New/consistent key (matches docs + e2e tests) — keep `results` for backward compat.
        "documents": documents,
        "results": results,
        "total_results": len(search_results),
        "search_metadata": {
            "query": search_request.query,
            "search_type": search_request.search_type,
            "limit": search_request.limit,
            "similarity_threshold": search_request.similarity_threshold,
            "knowledge_bases_searched": [kb.name],
        },
    }


@router.post(
    "/search",
    summary="Search Multiple Knowledge Bases",
    description="Search across multiple knowledge bases and return a single fused results list",
)
async def search_multiple_knowledge_bases(
    search_request: MultiKBSearchRequest,
    current_user: Auth0User | None = Depends(get_optional_user),
) -> dict[str, Any]:
    per_kb_limit = search_request.per_kb_limit or search_request.limit

    # Keep searches bounded; strict validation is in the request model.
    semaphore = asyncio.Semaphore(5)

    async def run_one(kb_id: str):
        async with semaphore:
            kb = await get_kb_from_database(kb_id)
            if not kb._initialized:
                await kb.initialize()
            docs = await kb.search(
                query=search_request.query,
                limit=per_kb_limit,
                search_type=search_request.search_type,
                similarity_threshold=search_request.similarity_threshold,
                enable_query_rewrite=search_request.enable_query_rewrite,
                enable_query_expansion=search_request.enable_query_expansion,
                enable_hyde=search_request.enable_hyde,
                enable_surrounding_chunks=search_request.enable_surrounding_chunks,
                neighboring_chunks_count=search_request.neighboring_chunks_count,
                enable_mmr=search_request.enable_mmr,
                mmr_lambda=search_request.mmr_lambda,
                metadata_filters=search_request.metadata_filters,
                filters_sql=search_request.filters_sql,
                alpha=search_request.alpha,
                rrf_k=search_request.rrf_k,
                freshness_boost=search_request.freshness_boost,
                freshness_half_life_days=search_request.freshness_half_life_days,
                title_alpha=search_request.title_alpha,
                field_alphas=search_request.field_alphas,
                rerank=search_request.rerank,
                reranker_model=search_request.reranker_model,
            )
            return kb, docs

    try:
        kb_results = await asyncio.gather(*(run_one(kb_id) for kb_id in search_request.kb_ids))
    except (TypeError, ValueError) as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    all_docs = []
    kb_names = []
    for kb, docs in kb_results:
        kb_names.append(kb.name)
        all_docs.extend(docs or [])

    # Deterministic global ordering: score desc, id asc
    def _doc_key(doc: Any) -> tuple[float, str]:
        score = 0.0
        try:
            md = getattr(doc, "metadata", None) or {}
            score = float(md.get("score") or 0.0) if hasattr(md, "get") else 0.0
        except Exception:
            score = 0.0
        return (-score, str(getattr(doc, "id", "")))

    all_docs.sort(key=_doc_key)
    all_docs = all_docs[: search_request.limit]

    documents, results = search_documents_payload(all_docs)
    return {
        "documents": documents,
        "results": results,
        "total_results": len(all_docs),
        "search_metadata": {
            "query": search_request.query,
            "search_type": search_request.search_type,
            "limit": search_request.limit,
            "per_kb_limit": per_kb_limit,
            "knowledge_bases_searched": kb_names,
        },
    }


@router.get(
    "/search-defaults",
    summary="Get Knowledge Base Search Defaults",
    description="Returns the server-side YAML-derived defaults for KB search parameters.",
)
async def get_kb_search_defaults() -> dict[str, Any]:
    return get_search_defaults()
