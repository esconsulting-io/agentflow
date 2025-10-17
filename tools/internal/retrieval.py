"""
Retrieval capability tool for agents.

Uses @tool decorator for clean tool integration.
"""

import asyncio
import time
from collections.abc import AsyncGenerator
from typing import Any

from framework import tool
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import RetrievalResult
from framework.tools.exceptions import ToolError

logger = get_logger()


async def search_knowledge_bases(
    query: str,
    top_k: int = 5,
    search_type: str = "hybrid",
    similarity_threshold: float | None = None,
    enable_query_rewrite: bool = True,
    enable_query_expansion: bool = False,
    enable_hyde: bool = False,
    enable_surrounding_chunks: bool = False,
    neighboring_chunks_count: int = 0,
    metadata_filters: dict[str, Any] | None = None,
    kb_filter: list[str] | None = None,  # Optional list of KB IDs to search
    agent_name: str | None = None,
    # Advanced options
    dynamic_threshold_percentile: float | None = None,  # 0-100; when set, derive threshold per query
    mmr_lambda: float = 0.5,  # Diversification strength for MMR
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
        top_k: Maximum number of results to return
        search_type: Type of search ("semantic", "keyword", "hybrid")
        similarity_threshold: Minimum similarity score for semantic results
        enable_query_rewrite: Enable LLM-powered query rewriting
        enable_query_expansion: Expand query with related terms
        enable_hyde: Use HyDE technique
        enable_surrounding_chunks: Include neighboring chunks
        neighboring_chunks_count: Number of neighboring chunks
        metadata_filters: Filters for document metadata
        kb_filter: Optional list of KB IDs to limit search to (None = all KBs)
        agent_name: Name of calling agent for context
        dynamic_threshold_percentile: If provided, compute semantic scores' percentile and filter by it (ignores similarity_threshold for semantic part)
        mmr_lambda: Strength parameter (0..1) for MMR diversification (higher = more relevance, lower = more diversity)

    Returns:
        Dictionary with results in KnowledgeBaseSearchResponse format
    """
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

        # Get all available knowledge bases
        all_kbs = KnowledgeBase.list()

        # Default new options from global config if not explicitly set
        if dynamic_threshold_percentile is None:
            try:
                from framework.knowledge.search_config import (
                    get_global_dynamic_threshold_percentile,
                )

                dynamic_threshold_percentile = get_global_dynamic_threshold_percentile(None)
            except Exception:
                dynamic_threshold_percentile = None
        if mmr_lambda is None:
            try:
                from framework.knowledge.search_config import get_global_mmr_lambda

                mmr_lambda = get_global_mmr_lambda(0.5)  # type: ignore
            except Exception:
                mmr_lambda = 0.5  # type: ignore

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
                    "top_k": top_k,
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
                    "top_k": top_k,
                    "search_type": search_type,
                }

                # Add optional parameters if they are not None
                if similarity_threshold is not None:
                    search_kwargs["similarity_threshold"] = similarity_threshold
                if enable_query_rewrite:
                    search_kwargs["enable_query_rewrite"] = enable_query_rewrite
                if enable_query_expansion:
                    search_kwargs["enable_query_expansion"] = enable_query_expansion
                if enable_hyde:
                    search_kwargs["enable_hyde"] = enable_hyde
                if enable_surrounding_chunks:
                    search_kwargs["enable_surrounding_chunks"] = enable_surrounding_chunks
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
                return kb.name, results, duration_ms
            except asyncio.TimeoutError:
                duration_ms = round((time.time() - _t0) * 1000, 2)
                per_kb_errors.append(
                    {
                        "kb": getattr(kb, "id", getattr(kb, "name", "unknown")),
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
                        "kb": getattr(kb, "id", getattr(kb, "name", "unknown")),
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
                    faiss_total = 0
                    try:
                        idx = getattr(vdb, "index", None)
                        faiss_total = int(getattr(idx, "ntotal", 0)) if idx is not None else 0
                    except Exception:
                        faiss_total = 0
                    kb_debug.append(
                        {
                            "kb_name": kb.name,
                            "bm25_initialized": bm25,
                            "bm25_docs": bm25_docs,
                            "faiss_ntotal": faiss_total,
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
                    "top_k": top_k,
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

        # Cross-KB fusion using RRF over ranks from each KB list is complex here;
        # instead, sort by available score, then apply MMR diversification.
        # Score preference order: reranker score (if present) > rrf/weighted/semantic_score > bm25_normalized_score > generic score
        def score_of(d) -> float:
            m = getattr(d, "metadata", {}) or {}
            return float(
                m.get(
                    "weighted_score",
                    m.get(
                        "rrf_score",
                        m.get(
                            "semantic_score",
                            m.get("bm25_normalized_score", m.get("score", 0.0)),
                        ),
                    ),
                )
            )

        filtered_documents.sort(key=score_of, reverse=True)

        # Apply simple MMR diversification at chunk level using embedder similarity if available
        async def mmr_select(docs: list, k: int, lambda_param: float) -> list:
            if k <= 0 or not docs:
                return []
            selected: list = []
            candidates = docs.copy()
            # Precompute embeddings lazily for top-N pool to cap cost
            pool = candidates[: min(len(candidates), max(k * 5, k))]
            contents = [d.content for d in pool]
            embeddings = []
            kb_list = KnowledgeBase.list()
            if (
                kb_list
                and getattr(kb_list[0], "embedder", None)
                and hasattr(kb_list[0].embedder, "embed_documents")
            ):
                # Guard the embedder call with a timeout to prevent hanging
                try:
                    embeddings = await asyncio.wait_for(kb_list[0].embedder.embed_documents(contents), timeout=8.0)
                except asyncio.TimeoutError as e:
                    raise RuntimeError("Embedding generation timed out after 8 seconds") from e
                except Exception as e:
                    raise RuntimeError(f"Embedding generation failed: {e}") from e
            else:
                raise RuntimeError("No embedder available for MMR diversification")

            def sim(i: int, j: int) -> float:
                if not embeddings:
                    return 0.0
                try:
                    import numpy as np
                except Exception:
                    return 0.0
                a = np.array(embeddings[i])
                b = np.array(embeddings[j])
                denom = (np.linalg.norm(a) * np.linalg.norm(b)) or 1.0
                return float(np.dot(a, b) / denom)

            selected_indices: list[int] = []
            while pool and len(selected) < k:
                if not selected_indices:
                    selected.append(pool[0])
                    selected_indices.append(0)
                    pool.pop(0)
                    continue
                # pick argmax of lambda*relevance - (1-lambda)*max_sim_to_selected
                best_idx = 0
                best_score = -1e9
                for idx, d in enumerate(pool):
                    rel = score_of(d)
                    max_sim = 0.0
                    if embeddings:
                        for si in selected_indices:
                            max_sim = max(max_sim, sim(idx, si))
                    mmr_score = lambda_param * rel - (1.0 - lambda_param) * max_sim
                    if mmr_score > best_score:
                        best_score = mmr_score
                        best_idx = idx
                selected.append(pool[best_idx])
                # maintain indices: shift by removing element
                pool.pop(best_idx)
            return selected

        diversified = await mmr_select(filtered_documents, top_k, mmr_lambda)
        final_documents = diversified if diversified else filtered_documents[:top_k]

        # Prepare results in KnowledgeBaseSearchResponse format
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
            
            # source_file is required - fail if missing
            source_file = metadata.get("source_file")
            if not source_file:
                raise ValueError(f"Document missing 'source_file' in metadata. Doc ID: {getattr(doc, 'id', 'unknown')}")
            
            # For user-facing display, prefer original search scores over fusion scores
            # Fusion scores (RRF) are mathematically sound but not intuitive (e.g., 1.6%)
            
            # Get source field from metadata (check both top-level and custom for enriched documents)
            source = metadata.get("source")
            if not source:
                custom = metadata.get("custom", {})
                source = custom.get("source") if isinstance(custom, dict) else None
            if not source:
                raise ValueError(f"Document missing 'source' field in metadata. Doc ID: {getattr(doc, 'id', 'unknown')}")
            
            # Helper function to get field from metadata (check both top-level and custom)
            def get_metadata_field(field_name: str):
                # Check top level first
                value = metadata.get(field_name)
                if value is not None:
                    return value
                # Check custom metadata
                custom = metadata.get("custom", {})
                if isinstance(custom, dict):
                    return custom.get(field_name)
                return None

            if source == "semantic":
                # Pure semantic result - MUST have semantic_score (check both locations)
                semantic_score = metadata.get("semantic_score")
                if semantic_score is None:
                    custom = metadata.get("custom", {})
                    semantic_score = custom.get("semantic_score") if isinstance(custom, dict) else None
                
                # DEBUG: Log what we found
                logger.info(f"DEBUG: Doc {getattr(doc, 'id', 'unknown')[:50]}, semantic_score={semantic_score}, has_custom={bool(metadata.get('custom'))}")
                
                if semantic_score is None:
                    raise ValueError(f"Semantic result missing 'semantic_score'. Doc ID: {getattr(doc, 'id', 'unknown')}")
                score = semantic_score
                
            elif source == "keyword":
                # Pure keyword result - MUST have bm25_normalized_score (check both locations)
                bm25_score = metadata.get("bm25_normalized_score")
                if bm25_score is None:
                    custom = metadata.get("custom", {})
                    bm25_score = custom.get("bm25_normalized_score") if isinstance(custom, dict) else None
                if bm25_score is None:
                    raise ValueError(f"Keyword result missing 'bm25_normalized_score'. Doc ID: {getattr(doc, 'id', 'unknown')}")
                score = bm25_score
                
            elif source == "both":
                # Hybrid result - MUST have both scores (check both locations for each)
                semantic_score = metadata.get("semantic_score")
                if semantic_score is None:
                    custom = metadata.get("custom", {})
                    semantic_score = custom.get("semantic_score") if isinstance(custom, dict) else None
                
                bm25_score = metadata.get("bm25_normalized_score")
                if bm25_score is None:
                    custom = metadata.get("custom", {})
                    bm25_score = custom.get("bm25_normalized_score") if isinstance(custom, dict) else None
                
                if semantic_score is None or bm25_score is None:
                    raise ValueError(
                        f"Hybrid result missing required scores. Has semantic: {semantic_score is not None}, "
                        f"Has bm25: {bm25_score is not None}. Doc ID: {getattr(doc, 'id', 'unknown')}"
                    )
                score = max(semantic_score, bm25_score)
                
            else:
                raise ValueError(f"Unknown source type: '{source}'. Expected 'semantic', 'keyword', or 'both'")
            
            # Update metadata.score to match the display score
            # Set at both levels for compatibility
            metadata["score"] = score
            custom = metadata.get("custom", {})
            if isinstance(custom, dict):
                custom["score"] = score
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

            formatted_results.append({"chunk": chunk_data, "score": float(score)})

        # Sort by score desc
        formatted_results.sort(key=lambda x: x["score"], reverse=True)

        return {
            "results": formatted_results,
            "total_results": len(formatted_results),
            "search_metadata": {
                "query": query,
                "search_type": search_type,
                "top_k": top_k,
                "similarity_threshold": effective_threshold,
                "threshold_applied_to": {
                    "semantic": "all_results",
                    "keyword": "not_applicable",
                    "hybrid": "semantic_only",
                }.get(search_type, "all_results"),
                "explanation": f"Results from {len(kb_names_searched)} knowledge base(s) using {search_type} search, ranked with diversification",
                "advanced_features": {
                    "query_rewrite": enable_query_rewrite,
                    "query_expansion": enable_query_expansion,
                    "hyde": enable_hyde,
                    "surrounding_chunks": enable_surrounding_chunks,
                    "neighboring_chunks_count": (neighboring_chunks_count if enable_surrounding_chunks else 0),
                    "dynamic_threshold_percentile": dynamic_threshold_percentile,
                    "mmr_lambda": mmr_lambda,
                },
                "processing_time_ms": round((time.time() - start_time) * 1000, 2),
                "knowledge_bases_searched": kb_names_searched,
                "errors": per_kb_errors,
                "kb_timings": per_kb_timings,
            },
        }

    except Exception as e:
        logger.error(f"Error in shared search function: {e}")
        return {
            "results": [],
            "total_results": 0,
            "search_metadata": {
                "query": query,
                "search_type": search_type,
                "top_k": top_k,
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
                },
                "processing_time_ms": round((time.time() - start_time) * 1000, 2),
                "knowledge_bases_searched": [],
            },
        }


async def describe_kb_metadata(kb_ids: list[str]) -> "pd.DataFrame":
    """
    Summarize metadata fields for the specified knowledge bases.

    Returns a pandas DataFrame with columns:
    - kb_id, kb_name, field, types, coverage_pct, example
    """
    try:
        import pandas as pd  # Local import to keep tool light if pandas unused
    except Exception as e:
        raise RuntimeError(f"pandas is required for describe_kb_metadata: {e}") from e

    rows: list[dict[str, Any]] = []

    for kb_id in kb_ids or []:
        kb = KnowledgeBase.get(kb_id)
        if kb is None:
            continue

        # Collect documents from vector DB (supports FAISS test path)
        docs: list[Any] = []
        try:
            if hasattr(kb, "vector_db") and hasattr(kb.vector_db, "doc_map"):
                docs = list(getattr(kb.vector_db, "doc_map", {}).values())
        except Exception:
            docs = []

        total = max(len(docs), 1)  # avoid div-by-zero for empty KBs

        # Aggregate field stats
        field_presence: dict[str, int] = {}
        field_types: dict[str, set] = {}
        field_example: dict[str, Any] = {}

        for d in docs:
            md_obj = getattr(d, "metadata", {})
            if hasattr(md_obj, "model_dump"):
                md = md_obj.model_dump()
            elif isinstance(md_obj, dict):
                md = md_obj
            else:
                md = {}

            # If DocumentMetadata nests custom fields under 'custom', merge shallowly
            if isinstance(md.get("custom"), dict):
                md = {**md, **md.get("custom", {})}

            for k, v in md.items():
                if v is None:
                    continue
                field_presence[k] = field_presence.get(k, 0) + 1
                field_types.setdefault(k, set()).add(type(v).__name__)
                if k not in field_example:
                    field_example[k] = v

        for field_name, present_count in field_presence.items():
            rows.append(
                {
                    "kb_id": kb.id,
                    "kb_name": kb.name,
                    "field": field_name,
                    "types": ",".join(sorted(field_types.get(field_name, set()))),
                    "coverage_pct": round((present_count / total) * 100.0, 2),
                    "example": field_example.get(field_name),
                }
            )

    # Ensure DataFrame has expected columns even if empty
    df = pd.DataFrame(rows, columns=["kb_id", "kb_name", "field", "types", "coverage_pct", "example"])
    return df


@tool(
    agent="MainAgent",
    tags=["retrieval", "capability"],
    group="Agent Capabilities",
    icon="circle_stack",
    description="Search configured knowledge bases for relevant information",
)
async def retrieval(
    query: str,
    conversation_history: list[dict[str, Any]] | None = None,
    agent_name: str | None = None,
    knowledge_bases: list[str] | None = None,  # Optional list of KB IDs to search (None = search all)
    top_k: int = 5,
    search_type: str = "hybrid",  # Default to hybrid for best results
    similarity_threshold: float | None = None,
    enable_query_rewrite: bool = False,  # Enable LLM query enhancement (opt-in to avoid timeouts)
    enable_query_expansion: bool = False,  # Enable query expansion by default
    enable_hyde: bool = False,  # Enable HyDE by default
    enable_surrounding_chunks: bool = False,  # Keep disabled to avoid overwhelming results
    neighboring_chunks_count: int = 0,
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
        top_k (int, optional):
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
        f"[Retrieval] Starting retrieval tool execution: query='{query}', top_k={top_k}, search_type='{search_type}', kb_filter={knowledge_bases}"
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
            top_k=top_k,
            search_type=search_type,
            similarity_threshold=similarity_threshold,
            enable_query_rewrite=enable_query_rewrite,
            enable_query_expansion=enable_query_expansion,
            enable_hyde=enable_hyde,
            enable_surrounding_chunks=enable_surrounding_chunks,
            neighboring_chunks_count=neighboring_chunks_count,
            metadata_filters=metadata_filters,
            kb_filter=knowledge_bases,  # Search specified KBs or all if None
            agent_name=agent_name,
            dynamic_threshold_percentile=kwargs.get("dynamic_threshold_percentile"),
            mmr_lambda=kwargs.get("mmr_lambda", 0.5),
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
                "top_k": top_k,
                "similarity_threshold": similarity_threshold,
                "threshold_applied_to": "all_results",
                "explanation": f"Retrieval tool timed out after {timeout_limit} seconds",
                "advanced_features": {
                    "query_rewrite": enable_query_rewrite,
                    "query_expansion": enable_query_expansion,
                    "hyde": enable_hyde,
                    "surrounding_chunks": enable_surrounding_chunks,
                    "neighboring_chunks_count": (neighboring_chunks_count if enable_surrounding_chunks else 0),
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
                kb_stats = kb.get_stats()

                # Build comprehensive metadata
                kb_metadata = {
                    "id": kb.id,
                    "name": kb.name,
                    "description": getattr(kb, "description", ""),
                    "file_count": len(getattr(kb, "source_paths", [])),
                    "chunk_count": kb_stats.get("total_chunks", 0),
                    "created_at": kb_stats.get("created_at", ""),
                    "updated_at": kb_stats.get("updated_at", ""),
                    "search_type": (kb.search_type.value if hasattr(kb.search_type, "value") else str(kb.search_type)),
                    "enable_reranking": getattr(kb, "enable_reranking", False),
                    "enable_query_rewrite": getattr(kb, "enable_query_rewriting", False),
                }

                # Add optional fields if they exist
                if hasattr(kb, "group") and kb.group:
                    kb_metadata["group"] = kb.group
                if hasattr(kb, "tags") and kb.tags:
                    kb_metadata["tags"] = kb.tags

                kb_list.append(kb_metadata)

            except Exception as e:
                logger.warning(f"Error getting metadata for KB '{kb.name}': {e}")
                # Still include basic info if detailed stats fail
                kb_list.append(
                    {
                        "id": kb.id,
                        "name": kb.name,
                        "description": getattr(kb, "description", ""),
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
