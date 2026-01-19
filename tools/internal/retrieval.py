"""
Retrieval capability tool for agents.

Uses @tool decorator for clean tool integration.
"""

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncGenerator
from typing import Any

from framework import tool
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import RetrievalResult
from framework.exceptions import ToolError

logger = get_logger()

# In-memory TTL cache for KB search results (per-process, short TTL to avoid stale retrieval).
_kb_search_cache: dict[str, tuple[dict[str, Any], float]] = {}
_KB_CACHE_TTL_SEC = 30  # Short TTL for retrieval results
_KB_CACHE_MAX_SIZE = 100  # Max cached queries per process


def _make_kb_cache_key(query: str, limit: int, search_type: str, kb_filter: list[str] | None, **kwargs) -> str:
    """Generate stable cache key from search parameters."""
    # Include critical params that change results
    key_obj = {
        "query": query.lower().strip(),
        "limit": limit,
        "search_type": search_type,
        "kb_filter": sorted(kb_filter or []),
        # Include other knobs that affect results
        "similarity_threshold": kwargs.get("similarity_threshold"),
        "enable_query_rewrite": kwargs.get("enable_query_rewrite", True),
        "enable_query_expansion": kwargs.get("enable_query_expansion", False),
        "enable_hyde": kwargs.get("enable_hyde", False),
        "enable_mmr": kwargs.get("enable_mmr", True),
        "mmr_lambda": kwargs.get("mmr_lambda", 0.5),
        "metadata_filters": kwargs.get("metadata_filters"),
    }
    key_str = json.dumps(key_obj, sort_keys=True)
    return hashlib.sha256(key_str.encode()).hexdigest()[:16]


def _evict_expired_kb_cache():
    """Remove expired entries from KB cache."""
    now = time.time()
    expired = [k for k, (_, ts) in _kb_search_cache.items() if now - ts > _KB_CACHE_TTL_SEC]
    for k in expired:
        _kb_search_cache.pop(k, None)


def _maybe_evict_lru_kb_cache():
    """If cache exceeds max size, evict oldest entries."""
    if len(_kb_search_cache) > _KB_CACHE_MAX_SIZE:
        # Sort by timestamp (oldest first), remove oldest 20%
        sorted_items = sorted(_kb_search_cache.items(), key=lambda x: x[1][1])
        to_remove = max(1, len(sorted_items) // 5)
        for k, _ in sorted_items[:to_remove]:
            _kb_search_cache.pop(k, None)


async def search_knowledge_bases(
    query: str,
    limit: int = 5,
    search_type: str = "hybrid",
    similarity_threshold: float | None = None,
    enable_query_rewrite: bool = True,
    enable_query_expansion: bool = False,
    enable_hyde: bool = False,
    enable_surrounding_chunks: bool = False,
    neighboring_chunks_count: int = 0,
    enable_mmr: bool = True,  # Enable diversity control by default
    mmr_lambda: float = 0.5,
    metadata_filters: dict[str, Any] | None = None,
    kb_filter: list[str] | None = None,  # Optional list of KB IDs to search
    agent_name: str | None = None,
    # Advanced options (not exposed to agents, internal use only)
    dynamic_threshold_percentile: float | None = None,  # 0-100; when set, derive threshold per query
    # passthroughs accepted by vector backends/endpoints
    filters_sql: str | None = None,
    alpha: float | None = None,
    rrf_k: float | None = None,
    freshness_boost: float | None = None,
    freshness_half_life_days: float | None = None,
    title_alpha: float | None = None,
    query_title_embedding: list[float] | None = None,
    field_alphas: dict[str, float] | None = None,
    query_field_embeddings: dict[str, list[float]] | None = None,
    rerank: bool | None = None,
    reranker_model: str | None = None,
) -> dict[str, Any]:
    """
    Shared search function for knowledge bases.

    This function provides the core search logic used by both the retrieval tool
    and the KB search endpoints, ensuring feature parity and consistency.

    Args:
        query: Search query string
        limit: Maximum number of results to return
        search_type: Type of search ("semantic", "keyword", "hybrid")
        similarity_threshold: Minimum similarity score for semantic results
        enable_query_rewrite: Enable LLM-powered query rewriting
        enable_query_expansion: Expand query with related terms
        enable_hyde: Use HyDE technique
        enable_surrounding_chunks: Include neighboring chunks
        neighboring_chunks_count: Number of neighboring chunks
        enable_mmr: Enable MMR diversity control (default: True)
        mmr_lambda: Diversity control parameter (0.0 to 1.0, default: 0.5)
        metadata_filters: Filters for document metadata
        kb_filter: Optional list of KB IDs to limit search to (None = all KBs)
        agent_name: Name of calling agent for context
        dynamic_threshold_percentile: If provided, compute semantic scores' percentile and filter by it (ignores similarity_threshold for semantic part)

    Returns:
        Dictionary with results in KnowledgeBaseSearchResponse format
    """
    # Check cache first
    cache_key = _make_kb_cache_key(
        query=query,
        limit=limit,
        search_type=search_type,
        kb_filter=kb_filter,
        similarity_threshold=similarity_threshold,
        enable_query_rewrite=enable_query_rewrite,
        enable_query_expansion=enable_query_expansion,
        enable_hyde=enable_hyde,
        enable_mmr=enable_mmr,
        mmr_lambda=mmr_lambda,
        metadata_filters=metadata_filters,
    )
    
    _evict_expired_kb_cache()
    
    if cache_key in _kb_search_cache:
        cached_result, cached_at = _kb_search_cache[cache_key]
        age_sec = time.time() - cached_at
        if age_sec < _KB_CACHE_TTL_SEC:
            logger.debug(f"KB search cache HIT (age={age_sec:.1f}s, key={cache_key[:8]})")
            return cached_result
    
    start_time = time.time()

    try:
        # Ensure we only return JSON-serializable structures
        def _to_jsonable(value):
            try:
                # Primitives and None are fine
                if value is None or isinstance(value, (str, int, float, bool)):
                    return value
                # Dict-like
                if isinstance(value, dict):
                    return {str(_to_jsonable(k)): _to_jsonable(v) for k, v in value.items()}
                # Sequences and sets
                if isinstance(value, (list, tuple, set)):
                    return [_to_jsonable(v) for v in value]
                # Pydantic models
                if hasattr(value, "model_dump"):
                    return _to_jsonable(value.model_dump())
                if hasattr(value, "dict"):
                    try:
                        return _to_jsonable(value.dict())
                    except Exception:
                        pass
                # Numpy scalars/arrays (optional)
                try:
                    import numpy as _np  # type: ignore

                    if isinstance(value, (_np.floating, _np.integer)):
                        return value.item()
                    if isinstance(value, _np.ndarray):
                        return value.tolist()
                except Exception:
                    pass
                # Fallback to string
                return str(value)
            except Exception:
                return None

        # Get all available knowledge bases - prefer in-memory registry, fallback to database
        # Try in-memory registry first (much faster)
        all_kbs = KnowledgeBase.list()
        
        # If registry is empty, load from database (startup scenario)
        if not all_kbs:
            logger.info("KB registry empty, loading from database...")
            from framework.database.connection import get_database
            from framework.database.migration_models import KnowledgeBaseModel
            import sqlalchemy as sa
            
            db = await get_database()
            
            async with db.async_session_factory() as session:
                # Get all public KBs (search function doesn't have user context for tenant filtering)
                result = await session.execute(
                    sa.select(KnowledgeBaseModel).where(
                        KnowledgeBaseModel.is_public == True
                    ).limit(100)
                )
                kb_records = result.scalars().all()
            
            # Load each KB from database and initialize
            for record in kb_records:
                kb = await KnowledgeBase.load_from_database(record.id)
                if kb:
                    # Ensure KB is initialized to access vector_db for search
                    if not kb._initialized:
                        try:
                            await kb.initialize()
                        except Exception as e:
                            logger.warning(f"Could not initialize KB '{kb.name}' for search: {e}")
                            continue
                    all_kbs.append(kb)

        # Default dynamic_threshold_percentile from global config if not explicitly set
        if dynamic_threshold_percentile is None:
            try:
                from framework.knowledge.search_config import (
                    get_global_dynamic_threshold_percentile,
                )

                dynamic_threshold_percentile = get_global_dynamic_threshold_percentile(None)
            except Exception:
                dynamic_threshold_percentile = None

        # Filter to specific KBs if requested (supports both ID and name)
        if kb_filter:
            available_kbs = [kb for kb in all_kbs if kb.id in kb_filter or kb.name in kb_filter]
        else:
            available_kbs = all_kbs

        if not available_kbs:
            return {
                "results": [],
                "total_results": 0,
                "search_metadata": {
                    "query": query,
                    "search_type": search_type,
                    "limit": limit,
                    "similarity_threshold": similarity_threshold,
                    "threshold_applied_to": {
                        "semantic": "all_results",
                        "keyword": "not_applicable",
                        "hybrid": "semantic_only",
                    }.get(search_type, "all_results"),
                    "explanation": f"No knowledge bases available{' matching filter' if kb_filter else ''}",
                    "advanced_features": {
                        "query_rewrite": enable_query_rewrite,
                        "query_expansion": enable_query_expansion,
                        "hyde": enable_hyde,
                        "surrounding_chunks": enable_surrounding_chunks,
                        "neighboring_chunks_count": (neighboring_chunks_count if enable_surrounding_chunks else 0),
                        "enable_mmr": enable_mmr,
                        "mmr_lambda": mmr_lambda,
                    },
                    "processing_time_ms": round((time.time() - start_time) * 1000, 2),
                    "knowledge_bases_searched": [],
                },
            }

        kb_names_searched = []
        per_kb_errors: list[dict[str, Any]] = []
        per_kb_timings: list[dict[str, Any]] = []

        # Concurrency: search all KBs in parallel with per-KB timeouts
        # Increased timeout to allow for embedder initialization (model download can take 5+ minutes)
        KB_SEARCH_TIMEOUT_SEC = 120

        async def search_single_kb(kb) -> tuple[str, list, float]:
            try:
                _t0 = time.time()
                # Start with basic parameters and gradually add advanced ones
                search_kwargs = {
                    "query": query,
                    "limit": limit,
                    "search_type": search_type,
                }

                # Add optional parameters if they are not None
                if similarity_threshold is not None:
                    search_kwargs["similarity_threshold"] = similarity_threshold
                if enable_query_rewrite:
                    search_kwargs["enable_query_rewrite"] = True
                if enable_query_expansion:
                    search_kwargs["enable_query_expansion"] = True
                if enable_hyde:
                    search_kwargs["enable_hyde"] = True
                # Pass MMR and context expansion to kb.search (happens per-KB)
                if enable_mmr:
                    search_kwargs["enable_mmr"] = True
                    search_kwargs["mmr_lambda"] = mmr_lambda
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
                if query_title_embedding is not None:
                    search_kwargs["query_title_embedding"] = query_title_embedding
                if field_alphas:
                    search_kwargs["field_alphas"] = field_alphas
                if query_field_embeddings:
                    search_kwargs["query_field_embeddings"] = query_field_embeddings
                if rerank is not None:
                    search_kwargs["rerank"] = rerank
                if reranker_model:
                    search_kwargs["reranker_model"] = reranker_model

                coro = kb.search(**search_kwargs)
                results = await asyncio.wait_for(coro, timeout=KB_SEARCH_TIMEOUT_SEC)
                duration_ms = round((time.time() - _t0) * 1000, 2)
                logger.info(f"KB '{kb.name}' search returned {len(results)} documents")
                return kb.name, results, duration_ms
            except asyncio.TimeoutError:
                duration_ms = round((time.time() - _t0) * 1000, 2)
                per_kb_errors.append(
                    {
                        "kb": kb.id,
                        "error": "timeout",
                        "message": f"KB search exceeded {KB_SEARCH_TIMEOUT_SEC}s",
                    }
                )
                logger.warning(f"KB '{kb.name}' search timed out after {KB_SEARCH_TIMEOUT_SEC}s")
                return kb.name, [], duration_ms
            except Exception as e:
                duration_ms = round((time.time() - _t0) * 1000, 2)
                per_kb_errors.append(
                    {
                        "kb": kb.id,
                        "error": type(e).__name__,
                        "message": str(e)[:500],  # Truncate to avoid including complex objects
                    }
                )
                logger.warning(f"Error searching KB '{kb.name}' with {search_type} search: {e}")
                return kb.name, [], duration_ms

        # Sequential execution
        per_kb: list[tuple[str, list, float]] = []
        for kb in available_kbs:
            per_kb.append(await search_single_kb(kb))

        # Cross-KB RRF fusion across per-KB ranked lists
        def rrf_fuse(per_kb_lists: list[tuple[str, list]], k_param: float = 60.0) -> list:
            doc_scores: dict[str, float] = {}
            doc_sources: dict[str, list[str]] = {}
            doc_first_obj: dict[str, Any] = {}
            for kb_name, docs in per_kb_lists:
                for rank, doc in enumerate(docs, 1):
                    doc_id = getattr(doc, "id", None) or doc.metadata.get("id") if hasattr(doc, "metadata") else None
                    if doc_id is None:
                        # fallback: content hash
                        doc_id = str(hash(getattr(doc, "content", "")))
                    doc_first_obj.setdefault(doc_id, doc)
                    doc_scores[doc_id] = doc_scores.get(doc_id, 0.0) + (1.0 / (k_param + rank))
                    doc_sources.setdefault(doc_id, [])
                    if kb_name not in doc_sources[doc_id]:
                        doc_sources[doc_id].append(kb_name)
            fused = []
            for doc_id, score in doc_scores.items():
                doc = doc_first_obj[doc_id]
                # enhance metadata
                metadata = getattr(doc, "metadata", {}) or {}
                metadata = {
                    **metadata,
                    "score": float(score),  # ALWAYS normalize final score to "score" field
                    "rrf_score": float(score),  # Keep rrf_score for debugging/transparency
                    "fusion_sources": doc_sources.get(doc_id, []),
                }
                # Produce a shallow copy Document preserving id/content but updated metadata
                try:
                    from framework.knowledge.base import Document as KBDocument

                    fused_doc = KBDocument(
                        id=getattr(doc, "id", doc_id),
                        content=doc.content,
                        metadata=metadata,
                    )
                except Exception:
                    fused_doc = doc
                    if hasattr(fused_doc, "metadata"):
                        fused_doc.metadata = metadata
                fused.append((fused_doc, score))
            fused.sort(key=lambda x: x[1], reverse=True)
            return [d for d, _ in fused]

        # Collect timings and build fusion input
        fused_documents = rrf_fuse([(name, docs) for (name, docs, _dur) in per_kb])
        per_kb_timings = [
            {"kb_name": name, "duration_ms": dur, "result_count": len(docs)} for (name, docs, dur) in per_kb
        ]

        # Flatten and collect KB names searched
        kb_names_searched = [kb_name for kb_name, docs, _dur in per_kb if docs]
        all_documents: list = fused_documents

        # Early return if nothing, include per-KB debug diagnostics
        if not all_documents:
            kb_debug = []
            try:
                for kb in available_kbs:
                    vdb = getattr(kb, "vector_db", None)
                    bm25 = bool(getattr(vdb, "bm25_index", None)) if vdb else False
                    bm25_docs = len(getattr(vdb, "doc_content_map", {}) or {}) if vdb else 0
                    kb_debug.append(
                        {
                            "kb_name": kb.name,
                            "bm25_initialized": bm25,
                            "bm25_docs": bm25_docs,
                        }
                    )
            except Exception:
                kb_debug = []
            return {
                "results": [],
                "total_results": 0,
                "search_metadata": {
                    "query": query,
                    "search_type": search_type,
                    "limit": limit,
                    "similarity_threshold": similarity_threshold,
                    "threshold_applied_to": {
                        "semantic": "all_results",
                        "keyword": "not_applicable",
                        "hybrid": "semantic_only",
                    }.get(search_type, "all_results"),
                    "explanation": f"No relevant documents found using {search_type} search across {len(available_kbs)} knowledge base(s)",
                    "advanced_features": {
                        "query_rewrite": enable_query_rewrite,
                        "query_expansion": enable_query_expansion,
                        "hyde": enable_hyde,
                        "surrounding_chunks": enable_surrounding_chunks,
                        "neighboring_chunks_count": (neighboring_chunks_count if enable_surrounding_chunks else 0),
                        "enable_mmr": enable_mmr,
                        "mmr_lambda": mmr_lambda,
                    },
                    "processing_time_ms": round((time.time() - start_time) * 1000, 2),
                    "knowledge_bases_searched": kb_names_searched,
                    "kb_debug": kb_debug,
                    "errors": per_kb_errors,
                    "kb_timings": per_kb_timings,
                },
            }

        # Optional dynamic percentile threshold on semantic scores
        def compute_dynamic_threshold(documents: list) -> float | None:
            try:
                # Pull semantic_score when available
                scores = [
                    d.metadata.get("semantic_score")
                    for d in documents
                    if hasattr(d, "metadata") and isinstance(d.metadata, dict) and "semantic_score" in d.metadata
                ]
                scores = [s for s in scores if isinstance(s, (int, float))]
                if not scores:
                    return None
                import numpy as np

                pct = dynamic_threshold_percentile if dynamic_threshold_percentile is not None else 90.0
                pct = max(0.0, min(100.0, pct))
                return float(np.percentile(scores, pct))
            except Exception as e:
                logger.debug(f"Dynamic threshold computation failed: {e}")
                return None

        effective_threshold = similarity_threshold
        if dynamic_threshold_percentile is not None:
            computed = compute_dynamic_threshold(all_documents)
            if computed is not None:
                effective_threshold = computed

        # Filter by effective threshold for semantic results only
        def keep_doc(doc) -> bool:
            if not hasattr(doc, "metadata") or not isinstance(doc.metadata, dict):
                return True
            src = doc.metadata.get("source", "")
            if src == "semantic" and effective_threshold is not None:
                return float(doc.metadata.get("semantic_score", 0.0)) >= float(effective_threshold)
            return True

        filtered_documents = [d for d in all_documents if keep_doc(d)]

        # Sort by score for consistent ordering
        def score_of(d) -> float:
            m = getattr(d, "metadata", {}) or {}
            return float(m.get("score", 0.0))

        filtered_documents.sort(key=score_of, reverse=True)
        
        # Limit results (MMR and context expansion already done per-KB in kb.search)
        final_documents = filtered_documents[:limit]

        # Prepare results in KnowledgeBaseSearchResponse format
        kb_name_to_id = {kb.name: kb.id for kb in available_kbs} if available_kbs else {}
        formatted_results = []
        for i, doc in enumerate(final_documents):
            raw_metadata = getattr(doc, "metadata", {}) or {}
            # Sanitize metadata to ensure JSON-safe content
            metadata = _to_jsonable(raw_metadata)
            if not isinstance(metadata, dict):
                metadata = {}
            
            # Flatten custom metadata (Pydantic DocumentMetadata puts scores in "custom" dict)
            if "custom" in metadata and isinstance(metadata["custom"], dict):
                # Merge custom fields into top-level metadata for API response
                custom_data = metadata.pop("custom")
                metadata = {**metadata, **custom_data}
            
            # Normalize metadata keys
            if "source" in metadata and "search_source" not in metadata:
                metadata = {**metadata, "search_source": metadata.get("source")}
            
            source_file = metadata.get("source_file") or metadata.get("filename") or "unknown"
            
            # For user-facing display, prefer original search scores over fusion scores
            # Fusion scores (RRF) are mathematically sound but not intuitive (e.g., 1.6%)
            
            # Get score from metadata (should already be set by kb.search())
            score = metadata.get("score", 0.0)
            content = doc.content
            word_count = len(content.split())
            char_count = len(content)
            chunk_index = metadata.get("chunk_number", metadata.get("chunk_index", i))
            chunk_data = {
                "id": getattr(doc, "id", f"doc_{i}"),
                "content": content,
                "metadata": metadata,
                "source_file": source_file,
                "chunk_index": chunk_index,
                "char_count": char_count,
                "word_count": word_count,
            }

            fusion_sources = metadata.get("fusion_sources")
            kb_name = metadata.get("kb_name")
            if not kb_name and isinstance(fusion_sources, list) and fusion_sources:
                kb_name = fusion_sources[0]
            kb_id = metadata.get("kb_id") or (kb_name_to_id.get(kb_name) if kb_name else None)

            formatted_results.append(
                {
                    "kb_id": kb_id,
                    "kb_name": kb_name or "",
                    "chunk": chunk_data,
                    "score": float(score),
                }
            )

        # Sort by score desc
        formatted_results.sort(key=lambda x: x["score"], reverse=True)

        result = {
            "results": formatted_results,
            "total_results": len(formatted_results),
            "search_metadata": {
                "query": query,
                "search_type": search_type,
                "limit": limit,
                "similarity_threshold": effective_threshold,
                "threshold_applied_to": {
                    "semantic": "all_results",
                    "keyword": "not_applicable",
                    "hybrid": "semantic_only",
                }.get(search_type, "all_results"),
                "explanation": f"Results from {len(kb_names_searched)} knowledge base(s) using {search_type} search with MMR diversity control",
                "advanced_features": {
                    "query_rewrite": enable_query_rewrite,
                    "query_expansion": enable_query_expansion,
                    "hyde": enable_hyde,
                    "surrounding_chunks": enable_surrounding_chunks,
                    "neighboring_chunks_count": (neighboring_chunks_count if enable_surrounding_chunks else 0),
                    "enable_mmr": enable_mmr,
                    "mmr_lambda": mmr_lambda,
                    "dynamic_threshold_percentile": dynamic_threshold_percentile,
                },
                "processing_time_ms": round((time.time() - start_time) * 1000, 2),
                "knowledge_bases_searched": kb_names_searched,
                "errors": per_kb_errors,
                "kb_timings": per_kb_timings,
            },
        }
        
        # Cache successful results
        _maybe_evict_lru_kb_cache()
        _kb_search_cache[cache_key] = (result, time.time())
        logger.debug(f"KB search cache MISS (cached new result, key={cache_key[:8]})")
        
        return result

    except Exception as e:
        logger.error(f"Error in shared search function: {e}")
        return {
            "results": [],
            "total_results": 0,
            "search_metadata": {
                "query": query,
                "search_type": search_type,
                "limit": limit,
                "similarity_threshold": similarity_threshold,
                "threshold_applied_to": {
                    "semantic": "all_results",
                    "keyword": "not_applicable",
                    "hybrid": "semantic_only",
                }.get(search_type, "all_results"),
                "explanation": f"Error occurred during {search_type} search: {str(e)}",
                "advanced_features": {
                    "query_rewrite": enable_query_rewrite,
                    "query_expansion": enable_query_expansion,
                    "hyde": enable_hyde,
                    "surrounding_chunks": enable_surrounding_chunks,
                    "neighboring_chunks_count": (neighboring_chunks_count if enable_surrounding_chunks else 0),
                    "enable_mmr": enable_mmr,
                    "mmr_lambda": mmr_lambda,
                },
                "processing_time_ms": round((time.time() - start_time) * 1000, 2),
                "knowledge_bases_searched": [],
            },
        }


@tool(
    agent="MainAgent",
    tags=["retrieval", "capability"],
    group="Agent Capabilities",
    icon="circle_stack",
    description="Search configured knowledge bases for relevant information",
    source_type="knowledge",
)
async def retrieval(
    query: str,
    conversation_history: list[dict[str, Any]] | None = None,
    agent_name: str | None = None,
    knowledge_bases: list[str] | None = None,  # Optional list of KB IDs to search (None = search all)
    limit: int = 5,
    search_type: str = "hybrid",  # Default to hybrid for best results
    similarity_threshold: float | None = None,
    enable_query_rewrite: bool = False,  # Enable LLM query enhancement (opt-in to avoid timeouts)
    enable_query_expansion: bool = False,  # Enable query expansion
    enable_hyde: bool = False,  # Enable HyDE
    enable_surrounding_chunks: bool = False,  # Keep disabled to avoid overwhelming results
    neighboring_chunks_count: int = 0,
    enable_mmr: bool = True,  # Enable diversity control (default: True for better results)
    mmr_lambda: float = 0.5,  # Diversity control (0=max diversity, 1=max relevance)
    metadata_filters: dict[str, Any] | None = None,
    **kwargs,  # Framework-injected context
) -> AsyncGenerator[RetrievalResult, None]:
    """
    Search knowledge bases for relevant information using advanced search capabilities.

    This tool can search across all configured knowledge bases or specific ones,
    returning results in the KnowledgeBaseSearchResponse format for consistency
    with the Knowledge Base API. Supports all advanced search features.

    Args:
        query (str): The search query string to find relevant documents.
            Should be a natural language question or topic.
        conversation_history (Optional[List[Dict[str, Any]]], optional):
            Previous conversation context for enhanced search relevance.
            Not currently used but available for future enhancements.
            Defaults to None.
        agent_name (Optional[str], optional):
            Name of the calling agent for context.
            Not currently used but available for future enhancements.
            Defaults to None.
        knowledge_bases (Optional[List[str]], optional):
            List of knowledge base IDs to search. If None, searches all
            available knowledge bases. Use list_knowledge_bases tool to
            discover available KBs and their IDs. Defaults to None.
        limit (int, optional):
            Maximum number of results to return across selected knowledge bases.
            Results are ranked by relevance score. Defaults to 5.
        search_type (str, optional):
            Type of search to perform. Options: "semantic", "keyword", "hybrid".
            "hybrid" combines both semantic and keyword search for best results.
            Defaults to "hybrid".
        similarity_threshold (Optional[float], optional):
            Minimum similarity score for semantic results (0.0 to 1.0).
            Only applies to semantic results in hybrid mode. Defaults to None.
        enable_query_rewrite (bool, optional):
            Enable LLM-powered query rewriting for better search results.
            Defaults to True for enhanced retrieval quality.
        enable_query_expansion (bool, optional):
            Expand query with related terms for broader search coverage.
            Defaults to False for more focused results.
        enable_hyde (bool, optional):
            Use HyDE (Hypothetical Document Embeddings) technique for better
            semantic matching. Defaults to False for standard search.
        enable_surrounding_chunks (bool, optional):
            Include neighboring chunks around each match for more context.
            Defaults to False to keep results focused.
        neighboring_chunks_count (int, optional):
            Number of neighboring chunks to include around each match.
            Only used when enable_surrounding_chunks=True. Defaults to 0.
        enable_mmr (bool, optional):
            Enable Maximal Marginal Relevance for result diversification.
            Reduces redundant results by balancing relevance vs diversity.
            Defaults to True for better result variety.
        mmr_lambda (float, optional):
            Diversity control parameter for Maximal Marginal Relevance (0.0 to 1.0).
            Higher values (e.g., 0.9) prioritize relevance, lower values (e.g., 0.3) 
            prioritize diversity to avoid redundant results. Defaults to 0.5 (balanced).
            Only used when enable_mmr=True.
        metadata_filters (Optional[Dict[str, Any]], optional):
            Filters for document metadata to narrow search scope.
            Defaults to None for no filtering.
        **kwargs: Framework-injected context parameters.

    Returns:
        AsyncGenerator[RetrievalResult, None]: A generator yielding a single
        RetrievalResult with structured knowledge base search results.

    Raises:
        Exception: Any errors during search are caught and returned in the
            result format with error details in the explanation field.
    """

    # Log the start of retrieval execution with key parameters
    logger.info(
        f"[Retrieval] Starting retrieval tool execution: query='{query}', limit={limit}, search_type='{search_type}', kb_filter={knowledge_bases}"
    )
    start_time = time.time()

    try:
        logger.info(f"[Retrieval] Calling search_knowledge_bases with query='{query}'")

        # Use structured timeout management for retrieval operations
        from framework.knowledge.internals.timeout_utils import (
            TimeoutCategory,
            timeout_manager,
        )

        # Use the shared search function for specified or all knowledge bases
        result = await timeout_manager.execute_with_timeout(
            search_knowledge_bases,
            category=TimeoutCategory.SEARCH,
            operation="retrieval_tool_search",
            batch_size=len(knowledge_bases) if knowledge_bases else None,
            query=query,
            limit=limit,
            search_type=search_type,
            similarity_threshold=similarity_threshold,
            enable_query_rewrite=enable_query_rewrite,
            enable_query_expansion=enable_query_expansion,
            enable_hyde=enable_hyde,
            enable_surrounding_chunks=enable_surrounding_chunks,
            neighboring_chunks_count=neighboring_chunks_count,
            enable_mmr=enable_mmr,
            mmr_lambda=mmr_lambda,
            metadata_filters=metadata_filters,
            kb_filter=knowledge_bases,  # Search specified KBs or all if None
            agent_name=agent_name,
            dynamic_threshold_percentile=kwargs.get("dynamic_threshold_percentile"),
            rerank=kwargs.get("rerank"),
        )

        execution_time = time.time() - start_time
        result_count = result.get("total_results", 0)
        logger.info(f"[Retrieval] Search completed successfully in {execution_time:.2f}s, found {result_count} results")

        # Convert to Pydantic model for structured content type
        retrieval_result = RetrievalResult(**result)
        logger.info(f"[Retrieval] Yielding RetrievalResult with {len(retrieval_result.results)} results")
        yield retrieval_result

        logger.info(f"[Retrieval] Tool execution completed successfully in {execution_time:.2f}s")

    except asyncio.TimeoutError:
        execution_time = time.time() - start_time
        # Get the timeout value from the manager
        from framework.knowledge.internals.timeout_utils import (
            TimeoutCategory,
            timeout_manager,
        )

        timeout_limit = timeout_manager.config.get_timeout(
            TimeoutCategory.SEARCH,
            "retrieval_tool_search",
            batch_size=len(knowledge_bases) if knowledge_bases else None,
        )

        logger.error(f"[Retrieval] Tool execution timed out after {execution_time:.2f}s (limit: {timeout_limit}s)")

        # Create a timeout-specific error result
        error_result = {
            "results": [],
            "total_results": 0,
            "search_metadata": {
                "query": query,
                "search_type": search_type,
                "limit": limit,
                "similarity_threshold": similarity_threshold,
                "threshold_applied_to": "all_results",
                "explanation": f"Retrieval tool timed out after {timeout_limit} seconds",
                "advanced_features": {
                    "query_rewrite": enable_query_rewrite,
                    "query_expansion": enable_query_expansion,
                    "hyde": enable_hyde,
                    "surrounding_chunks": enable_surrounding_chunks,
                    "neighboring_chunks_count": (neighboring_chunks_count if enable_surrounding_chunks else 0),
                    "enable_mmr": enable_mmr,
                    "mmr_lambda": mmr_lambda,
                },
                "processing_time_ms": round(execution_time * 1000, 2),
                "knowledge_bases_searched": [],
                "error": f"Timeout after {timeout_limit} seconds",
                "error_type": "TimeoutError",
            },
        }

        logger.info("[Retrieval] Yielding error result for timeout")
        yield RetrievalResult(**error_result)

        logger.info("[Retrieval] Timeout error handling completed, streaming should terminate properly")

    except GeneratorExit:
        # Handle async generator cleanup - consumer stopped consuming
        logger.info("[Retrieval] Generator exit - consumer stopped consuming")
        return
    except Exception as e:
        execution_time = time.time() - start_time
        logger.error(
            f"[Retrieval] Tool execution failed after {execution_time:.2f}s with error: {e}",
            exc_info=True,
        )

        # Don't mask retrieval failures with empty results - this hides real KB issues
        # Better to fail clearly so we can identify and fix knowledge base problems
        raise ToolError(
            f"Retrieval failed: {str(e)}",
            tool_name="retrieval",
            error_type="RETRIEVAL_EXECUTION_ERROR",
            is_retryable=True,
        ) from e


@tool(
    agent="MainAgent",
    tags=["retrieval", "discovery"],
    group="Agent Capabilities",
    icon="circle_stack",
    description="List available knowledge bases with metadata for targeted searching",
)
async def list_knowledge_bases(
    **kwargs,  # Framework-injected context
) -> AsyncGenerator[dict[str, Any], None]:
    """
    List all available knowledge bases with metadata for discovery and targeted searching.

    This tool returns comprehensive information about available knowledge bases
    including IDs, names, descriptions, and statistics. Use this information to
    identify relevant knowledge bases before calling the retrieval tool with
    specific knowledge_bases parameter.

    Args:
        **kwargs: Framework-injected context parameters.

    Returns:
        AsyncGenerator[Dict[str, Any], None]: A generator yielding a dictionary
        containing the list of knowledge bases with their metadata.

    Raises:
        Exception: Any errors during KB discovery are caught and returned
            in the result format with error details.
    """
    try:
        # Get all available knowledge bases
        all_kbs = KnowledgeBase.list()

        kb_list = []
        for kb in all_kbs:
            try:
                # Get basic KB info
                kb.to_dict()

                # Get statistics
                kb_stats = await kb.get_stats()

                # Build comprehensive metadata
                kb_metadata = {
                    "id": kb.id,
                    "name": kb.name,
                    "description": kb.description,
                    "file_count": len(kb.source_paths),
                    "chunk_count": kb_stats.get("total_chunks", 0),
                    "updated_at": kb_stats.get("updated_at", ""),
                    "vector_db_type": kb.vector_db_type,
                    "enable_reranking": bool(kb.reranker_model),
                    "enable_contextual_retrieval": bool(kb.contextual_model),
                }

                # Add optional fields
                kb_metadata["group"] = kb.group
                kb_metadata["tags"] = kb.tags

                kb_list.append(kb_metadata)

            except Exception as e:
                logger.warning(f"Error getting metadata for KB '{kb.name}': {e}")
                # Still include basic info if detailed stats fail
                kb_list.append(
                    {
                        "id": kb.id,
                        "name": kb.name,
                        "description": kb.description,
                        "error": f"Could not retrieve full metadata: {str(e)}",
                    }
                )

        # Sort by name for consistent ordering
        kb_list.sort(key=lambda x: x.get("name", ""))

        result = {
            "knowledge_bases": kb_list,
            "total_count": len(kb_list),
            "timestamp": time.time(),
        }

        logger.info(f"Retrieved metadata for {len(kb_list)} knowledge bases")
        yield result

    except Exception as e:
        logger.error(f"Error listing knowledge bases: {e}", exc_info=True)
        yield {
            "knowledge_bases": [],
            "total_count": 0,
            "error": f"Failed to list knowledge bases: {str(e)}",
            "timestamp": time.time(),
        }
