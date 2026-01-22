"""
Multi-KB search utility with RRF fusion.

This is the canonical implementation for searching across multiple knowledge bases.
Both the retrieval tool and API endpoints should use this to ensure consistent behavior.
"""

import asyncio
from typing import Any

from framework.knowledge.base import Document
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.mixins.result_fusion import fuse_cross_kb_results
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Timeout for individual KB searches (allows for embedder initialization)
KB_SEARCH_TIMEOUT_SEC = 120


async def search_knowledge_bases_by_ids(
    query: str,
    kb_ids: list[str],
    limit: int = 10,
    per_kb_limit: int | None = None,
    search_type: str = "hybrid",
    similarity_threshold: float | None = None,
    enable_query_rewrite: bool = False,
    enable_mmr: bool = True,
    mmr_lambda: float = 0.5,
    **kwargs,
) -> dict[str, Any]:
    """
    Convenience function to search KBs by ID list.
    
    This is a thin wrapper that loads KBs from the registry/database
    and calls search_multiple_kbs. Use this when you have KB IDs rather
    than KnowledgeBase objects.
    
    Args:
        query: Search query string
        kb_ids: List of knowledge base IDs or names to search
        limit: Maximum results to return
        search_type: "semantic", "keyword", or "hybrid"
        ... (other params passed through to search_multiple_kbs)
        
    Returns:
        Dict with keys: results, total_results, search_metadata
    """
    # Load KBs from registry first (fast), fallback to database
    all_kbs = KnowledgeBase.list()
    
    if not all_kbs:
        logger.info("KB registry empty, loading from database...")
        from app.endpoints.knowledge_bases.helpers import list_kbs_from_database
        all_kbs = await list_kbs_from_database(limit=100)
    
    # Filter to requested KBs
    knowledge_bases = [
        kb for kb in all_kbs
        if kb.id in kb_ids or kb.name in kb_ids
    ]
    
    if not knowledge_bases:
        return {
            "results": [],
            "total_results": 0,
            "search_metadata": {
                "query": query,
                "search_type": search_type,
                "limit": limit,
                "explanation": f"No knowledge bases found matching IDs: {kb_ids}",
                "knowledge_bases_searched": [],
            },
        }
    
    return await search_multiple_kbs(
        query=query,
        knowledge_bases=knowledge_bases,
        limit=limit,
        per_kb_limit=per_kb_limit,
        search_type=search_type,
        similarity_threshold=similarity_threshold,
        enable_query_rewrite=enable_query_rewrite,
        enable_mmr=enable_mmr,
        mmr_lambda=mmr_lambda,
        **kwargs,
    )


async def search_multiple_kbs(
    query: str,
    knowledge_bases: list[KnowledgeBase],
    limit: int = 10,
    per_kb_limit: int | None = None,
    search_type: str = "hybrid",
    similarity_threshold: float | None = None,
    enable_query_rewrite: bool = False,
    enable_query_expansion: bool = False,
    enable_hyde: bool = False,
    enable_surrounding_chunks: bool = False,
    neighboring_chunks_count: int = 0,
    enable_mmr: bool = True,
    mmr_lambda: float = 0.5,
    metadata_filters: dict[str, Any] | None = None,
    # Pass-through parameters for advanced search
    filters_sql: str | None = None,
    alpha: float | None = None,
    rrf_k: int | None = None,
    freshness_boost: float | None = None,
    freshness_half_life_days: float | None = None,
    title_alpha: float | None = None,
    field_alphas: dict[str, float] | None = None,
    rerank: bool | None = None,
    reranker_model: str | None = None,
    max_concurrency: int = 5,
) -> dict[str, Any]:
    """
    Search multiple knowledge bases and return fused results.
    
    This function handles:
    - Parallel KB initialization and search (with concurrency limit)
    - Per-KB timeout handling
    - Cross-KB RRF fusion for consistent ranking
    - Standardized response format
    
    Args:
        query: Search query string
        knowledge_bases: List of KnowledgeBase instances to search
        limit: Maximum results to return (after fusion)
        search_type: "semantic", "keyword", or "hybrid"
        ... (other search parameters passed through to KB.search)
        max_concurrency: Max parallel KB searches (default: 5)
        
    Returns:
        Dict with keys: results, total_results, search_metadata
    """
    import time
    start_time = time.time()
    
    if not knowledge_bases:
        return {
            "results": [],
            "total_results": 0,
            "search_metadata": {
                "query": query,
                "search_type": search_type,
                "limit": limit,
                "explanation": "No knowledge bases provided",
                "processing_time_ms": 0,
                "knowledge_bases_searched": [],
            },
        }
    
    effective_per_kb_limit = per_kb_limit or limit

    # Build common search kwargs
    search_kwargs: dict[str, Any] = {
        "query": query,
        "limit": effective_per_kb_limit,
        "search_type": search_type,
        "enable_mmr": enable_mmr,
        "mmr_lambda": mmr_lambda,
    }
    
    # Add optional parameters only if provided
    if similarity_threshold is not None:
        search_kwargs["similarity_threshold"] = similarity_threshold
    if enable_query_rewrite:
        search_kwargs["enable_query_rewrite"] = True
    if enable_query_expansion:
        search_kwargs["enable_query_expansion"] = True
    if enable_hyde:
        search_kwargs["enable_hyde"] = True
    if enable_surrounding_chunks:
        search_kwargs["enable_surrounding_chunks"] = True
    if neighboring_chunks_count:
        search_kwargs["neighboring_chunks_count"] = neighboring_chunks_count
    if metadata_filters:
        search_kwargs["metadata_filters"] = metadata_filters
    if filters_sql:
        search_kwargs["filters_sql"] = filters_sql
    if alpha is not None:
        search_kwargs["alpha"] = alpha
    if rrf_k is not None:
        search_kwargs["rrf_k"] = rrf_k
    if freshness_boost is not None:
        search_kwargs["freshness_boost"] = freshness_boost
    if freshness_half_life_days is not None:
        search_kwargs["freshness_half_life_days"] = freshness_half_life_days
    if title_alpha is not None:
        search_kwargs["title_alpha"] = title_alpha
    if field_alphas:
        search_kwargs["field_alphas"] = field_alphas
    if rerank is not None:
        search_kwargs["rerank"] = rerank
    if reranker_model:
        search_kwargs["reranker_model"] = reranker_model
    
    # Track per-KB results and errors
    per_kb_errors: list[dict[str, Any]] = []
    per_kb_timings: list[dict[str, Any]] = []
    semaphore = asyncio.Semaphore(max_concurrency)
    
    async def search_single_kb(kb: KnowledgeBase) -> tuple[str, list[Document], float]:
        """Search a single KB with timeout and error handling."""
        async with semaphore:
            kb_start = time.time()
            try:
                # Ensure KB is initialized
                if not kb._initialized:
                    await kb.initialize()
                
                # Execute search with timeout
                results = await asyncio.wait_for(
                    kb.search(**search_kwargs),
                    timeout=KB_SEARCH_TIMEOUT_SEC,
                )
                
                duration_ms = round((time.time() - kb_start) * 1000, 2)
                logger.info(f"KB '{kb.name}' search returned {len(results)} documents in {duration_ms}ms")
                return kb.name, results, duration_ms
                
            except asyncio.TimeoutError:
                duration_ms = round((time.time() - kb_start) * 1000, 2)
                per_kb_errors.append({
                    "kb_id": kb.id,
                    "kb_name": kb.name,
                    "error": "timeout",
                    "message": f"Search exceeded {KB_SEARCH_TIMEOUT_SEC}s",
                })
                logger.warning(f"KB '{kb.name}' search timed out after {KB_SEARCH_TIMEOUT_SEC}s")
                return kb.name, [], duration_ms
                
            except Exception as e:
                duration_ms = round((time.time() - kb_start) * 1000, 2)
                per_kb_errors.append({
                    "kb_id": kb.id,
                    "kb_name": kb.name,
                    "error": type(e).__name__,
                    "message": str(e)[:500],
                })
                logger.warning(f"Error searching KB '{kb.name}': {e}")
                return kb.name, [], duration_ms
    
    # Search all KBs in parallel
    search_tasks = [search_single_kb(kb) for kb in knowledge_bases]
    per_kb_results = await asyncio.gather(*search_tasks)
    
    # Record timings
    for kb_name, docs, duration_ms in per_kb_results:
        per_kb_timings.append({
            "kb_name": kb_name,
            "duration_ms": duration_ms,
            "result_count": len(docs),
        })
    
    # Prepare results for fusion (only KBs with results)
    fusion_input: list[tuple[str, list[Document]]] = [
        (kb_name, docs) for kb_name, docs, _ in per_kb_results if docs
    ]
    kb_names_searched = [kb_name for kb_name, docs, _ in per_kb_results if docs]
    
    if not fusion_input:
        return {
            "results": [],
            "total_results": 0,
            "search_metadata": {
                "query": query,
                "search_type": search_type,
                "limit": limit,
                "explanation": f"No results from {len(knowledge_bases)} knowledge base(s)",
                "processing_time_ms": round((time.time() - start_time) * 1000, 2),
                "knowledge_bases_searched": [kb.name for kb in knowledge_bases],
                "errors": per_kb_errors,
                "kb_timings": per_kb_timings,
            },
        }
    
    # Apply cross-KB RRF fusion
    fused_documents = fuse_cross_kb_results(fusion_input, k=rrf_k or 60)
    
    # Limit results
    final_documents = fused_documents[:limit]
    
    # Format results for response
    formatted_results = _format_search_results(final_documents, knowledge_bases)
    
    return {
        "results": formatted_results,
        "total_results": len(formatted_results),
        "search_metadata": {
            "query": query,
            "search_type": search_type,
            "limit": limit,
            "per_kb_limit": effective_per_kb_limit,
            "similarity_threshold": similarity_threshold,
            "explanation": f"Results from {len(kb_names_searched)} knowledge base(s) using {search_type} search with RRF fusion",
            "advanced_features": {
                "query_rewrite": enable_query_rewrite,
                "query_expansion": enable_query_expansion,
                "hyde": enable_hyde,
                "surrounding_chunks": enable_surrounding_chunks,
                "neighboring_chunks_count": neighboring_chunks_count if enable_surrounding_chunks else 0,
                "enable_mmr": enable_mmr,
                "mmr_lambda": mmr_lambda,
            },
            "processing_time_ms": round((time.time() - start_time) * 1000, 2),
            "knowledge_bases_searched": kb_names_searched,
            "errors": per_kb_errors if per_kb_errors else None,
            "kb_timings": per_kb_timings,
        },
    }


def _format_search_results(
    documents: list[Document],
    knowledge_bases: list[KnowledgeBase],
) -> list[dict[str, Any]]:
    """
    Format documents into the standard search result shape.
    
    Output matches the structure expected by RetrievalResult and API responses.
    """
    kb_name_to_id = {kb.name: kb.id for kb in knowledge_bases}
    
    formatted = []
    for i, doc in enumerate(documents):
        metadata = getattr(doc, "metadata", {}) or {}
        if hasattr(metadata, "model_dump"):
            metadata = metadata.model_dump()
        elif not isinstance(metadata, dict):
            metadata = dict(metadata) if hasattr(metadata, "items") else {}
        
        # Flatten custom metadata if present
        if "custom" in metadata and isinstance(metadata["custom"], dict):
            custom_data = metadata.pop("custom")
            metadata = {**metadata, **custom_data}
        
        content = getattr(doc, "content", "")
        source_file = metadata.get("source_file") or metadata.get("filename") or "unknown"
        score = metadata.get("score", metadata.get("rrf_score", 0.0))
        chunk_index = metadata.get("chunk_number", metadata.get("chunk_index", i))
        
        # Get KB info from fusion sources
        fusion_sources = metadata.get("fusion_sources", [])
        kb_name = metadata.get("kb_name")
        if not kb_name and fusion_sources:
            kb_name = fusion_sources[0]
        kb_id = metadata.get("kb_id") or kb_name_to_id.get(kb_name)
        
        formatted.append({
            "kb_id": kb_id,
            "kb_name": kb_name or "",
            "chunk": {
                "id": getattr(doc, "id", f"doc_{i}"),
                "content": content,
                "metadata": metadata,
                "source_file": source_file,
                "chunk_index": chunk_index,
                "char_count": len(content),
                "word_count": len(content.split()),
            },
            "score": float(score),
        })
    
    # Ensure sorted by score
    formatted.sort(key=lambda x: x["score"], reverse=True)
    return formatted
