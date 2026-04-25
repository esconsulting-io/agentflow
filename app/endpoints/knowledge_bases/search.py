import asyncio
from typing import Any

from fastapi import Depends, HTTPException, Path  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import get_kb_from_database, resolve_history_for_rewrite
from app.endpoints.knowledge_bases.models import KBSearchRequest, MultiKBSearchRequest
from app.endpoints.knowledge_bases.serialization import search_documents_payload
from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.knowledge.multi_kb_search import search_multiple_kbs
from framework.knowledge.search_config import get_search_defaults
from framework.middleware.auth0_middleware import Auth0User, get_current_user


def _website_requires_refresh(kb) -> bool:  # noqa: ANN001
    if getattr(kb, "source_type", None) != "website":
        return False
    website_config = (getattr(kb, "source_config", None) or {}).get("website") or {}
    return bool(website_config.get("needs_refresh"))


def _raise_if_website_requires_refresh(kb) -> None:  # noqa: ANN001
    if _website_requires_refresh(kb):
        raise HTTPException(
            status_code=409,
            detail=f"Website knowledge base '{kb.name}' must be refreshed before search",
        )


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
    current_user: Auth0User = Depends(get_current_user),
) -> dict[str, Any]:
    """
    Search a knowledge base for relevant documents.

    This endpoint provides comprehensive search capabilities including:
    - **Semantic search**: Uses embeddings to find semantically similar content
    - **Keyword search**: Uses BM25 algorithm for exact term matching
    - **Hybrid search**: Combines semantic and keyword search for best results
    - **Advanced features**: Query rewriting, HyDE, surrounding chunks, and more

    Search results are ranked by relevance and can be filtered using metadata
    with metadata filters for precise control over returned documents.
    """
    # Get KB from database and ensure it's initialized
    kb = await get_kb_from_database(id)
    _raise_if_website_requires_refresh(kb)

    if not kb._initialized:
        try:
            await kb.initialize()
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to initialize KB '{kb.name}' for search: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="Failed to initialize knowledge base") from e

    # Search using SearchParams
    from framework.knowledge.search_models import SearchParams

    history_for_rewrite = await resolve_history_for_rewrite(
        conversation_id=search_request.conversation_id,
        enable_query_rewrite=bool(search_request.enable_query_rewrite),
    )
    try:
        params = SearchParams(
            top_k=search_request.limit,
            search_type=search_request.search_type,
            similarity_threshold=search_request.similarity_threshold,
            enable_query_rewrite=search_request.enable_query_rewrite or False,
            enable_query_expansion=search_request.enable_query_expansion,
            enable_hyde=search_request.enable_hyde,
            enable_surrounding_chunks=search_request.enable_surrounding_chunks,
            neighboring_chunks_count=search_request.neighboring_chunks_count,
            enable_mmr=search_request.enable_mmr,
            mmr_lambda=search_request.mmr_lambda,
            metadata_filters=search_request.metadata_filters,
            filters_sql=search_request.filters_sql,
            alpha=search_request.alpha if search_request.alpha is not None else 0.5,
            rrf_k=search_request.rrf_k if search_request.rrf_k is not None else 60,
            freshness_boost=search_request.freshness_boost,
            freshness_half_life_days=search_request.freshness_half_life_days,
            title_alpha=search_request.title_alpha,
            field_alphas=search_request.field_alphas,
            rerank=search_request.rerank,
            conversation_history=history_for_rewrite,
        )
        search_results = await kb.search(query=search_request.query, params=params)
    except (TypeError, ValueError) as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Search failed for KB '{kb.name}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Search failed") from e

    documents = search_documents_payload(search_results)
    return {
        # Search results as UI-friendly chunks.
        "documents": documents,
        "total_results": len(documents),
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
    description="Search across multiple knowledge bases and return a single ranked result set",
)
async def search_multiple_knowledge_bases(
    search_request: MultiKBSearchRequest,
    current_user: Auth0User = Depends(get_current_user),
) -> dict[str, Any]:
    """Search across multiple knowledge bases and return ranked results."""
    # Load all requested KBs concurrently (bounded to avoid exhausting the DB pool)
    sem = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)

    async def _load(kb_id: str):
        async with sem:
            return await get_kb_from_database(kb_id)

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
    for kb in knowledge_bases:
        _raise_if_website_requires_refresh(kb)

    per_kb_limit = search_request.per_kb_limit or search_request.limit
    history_for_rewrite = await resolve_history_for_rewrite(
        conversation_id=search_request.conversation_id,
        enable_query_rewrite=bool(search_request.enable_query_rewrite),
    )

    try:
        result = await search_multiple_kbs(
            query=search_request.query,
            knowledge_bases=knowledge_bases,
            limit=search_request.limit,
            per_kb_limit=per_kb_limit,
            search_type=search_request.search_type,
            similarity_threshold=search_request.similarity_threshold,
            enable_query_rewrite=search_request.enable_query_rewrite or False,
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
            conversation_history=history_for_rewrite,
        )
    except (TypeError, ValueError) as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Multi-KB search failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Search failed") from e

    # Convert results to API format (results -> documents)
    # The shared utility returns "results", API expects "documents"
    documents = []
    for item in result.get("results", []):
        chunk = item.get("chunk", {})
        documents.append(
            {
                "id": chunk.get("id", ""),
                "content": chunk.get("content", ""),
                "metadata": chunk.get("metadata", {}),
                "source_file": chunk.get("source_file", ""),
                "chunk_index": chunk.get("chunk_index", 0),
                "char_count": chunk.get("char_count", 0),
                "word_count": chunk.get("word_count", 0),
            }
        )

    return {
        "documents": documents,
        "total_results": len(documents),
        "search_metadata": {
            "query": search_request.query,
            "search_type": search_request.search_type,
            "limit": search_request.limit,
            "per_kb_limit": per_kb_limit,
            "knowledge_bases_searched": result["search_metadata"].get("knowledge_bases_searched", []),
            "processing_time_ms": result["search_metadata"].get("processing_time_ms"),
            "fusion_method": "score_based",
        },
    }


@router.get(
    "/search-defaults",
    summary="Get Knowledge Base Search Defaults",
    description="Returns the server-side YAML-derived defaults for KB search parameters.",
)
async def get_kb_search_defaults() -> dict[str, Any]:
    return get_search_defaults()
