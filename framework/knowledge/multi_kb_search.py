"""
Multi-KB search utility.

This is the canonical implementation for searching across multiple knowledge bases.
Both the retrieval tool and API endpoints should use this to ensure consistent behavior.
"""

import asyncio
from dataclasses import replace
import time
from typing import Any, cast

from framework.knowledge.base import Document
from framework.knowledge.citation_locator import (
    build_kb_chunk_locator,
    build_kb_document_locator,
    explicit_chunk_index,
)
from framework.knowledge.document_source import (
    build_knowledge_base_viewer_locator,
    document_viewer_is_addressable,
)
from framework.knowledge.kb_lookup import list_knowledge_bases
from framework.knowledge.kb_search_model_view import chunk_section
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.mixins.result_fusion import fuse_cross_kb_results
from framework.knowledge.search_config import get_performance_constant
from framework.knowledge.search_contract import build_search_contract_metadata
from framework.knowledge.search_models import SearchParams, SearchType
from framework.knowledge.search_orchestrator import QueryProcessor
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text

logger = get_logger()


def log_retrieval_phase(phase: str, started: float, **data: object) -> None:
    """Log one timed retrieval phase (``started`` is a ``time.monotonic()`` reading)."""
    elapsed_ms = round((time.monotonic() - started) * 1000, 2)
    logger.info(
        f"[Retrieval] {phase} took {elapsed_ms}ms",
        event="retrieval.phase",
        data={"phase": phase, "ms": elapsed_ms, **data},
    )


def _get_kb_search_timeout() -> float:
    """Per-KB budget (init + search) in the multi-KB fan-out.

    Sits just above ``default_search_timeout`` (the ``KnowledgeBase.search``
    ceiling) so per-KB failures surface with the inner, specific error.
    Ladder documented in config/search_defaults.yaml.
    """
    return get_performance_constant("kb_search_timeout", 28)


def _search_type_value(params: SearchParams) -> str:
    return cast(SearchType, params.search_type).value


def _all_kbs_share_embedder(knowledge_bases: list[Any], shared_embedder: Any) -> bool:
    for kb in knowledge_bases:
        try:
            embedder = kb.embedder
        except AttributeError:
            return False
        if embedder is not shared_embedder:
            return False
    return True


async def search_knowledge_bases_by_ids(
    *,
    kb_ids: list[str],
    params: SearchParams,
    limit: int | None = None,
    per_kb_limit: int | None = None,
    max_concurrency: int = 5,
) -> dict[str, Any]:
    """
    Convenience function to search KBs by ID list.

    This is a thin wrapper that loads KBs from the registry/database
    and calls search_multiple_kbs. Use this when you have KB IDs rather
    than KnowledgeBase objects.

    Args:
        kb_ids: List of knowledge base IDs or names to search
        params: Search configuration
        limit: Maximum results to return

    Returns:
        Dict with keys: results, total_results, search_metadata
    """
    result_limit = limit if limit is not None else params.top_k
    search_type = _search_type_value(params)
    knowledge_bases = await list_knowledge_bases(limit=100, kb_ids=kb_ids)

    if not knowledge_bases:
        return {
            "results": [],
            "total_results": 0,
            "search_metadata": build_search_contract_metadata(
                query=params.query,
                search_type=search_type,
                limit=result_limit,
                similarity_threshold=params.similarity_threshold,
                multi_kb=True,
                knowledge_bases_searched=[],
                truncated=False,
            ),
        }

    return await search_multiple_kbs(
        knowledge_bases=knowledge_bases,
        params=params,
        limit=result_limit,
        per_kb_limit=per_kb_limit,
        max_concurrency=max_concurrency,
    )


async def search_multiple_kbs(
    *,
    knowledge_bases: list[KnowledgeBase],
    params: SearchParams,
    limit: int | None = None,
    per_kb_limit: int | None = None,
    max_concurrency: int = 5,
) -> dict[str, Any]:
    """
    Search multiple knowledge bases and return fused results.

    This function handles:
    - Parallel KB initialization and search (with concurrency limit)
    - Per-KB timeout handling
    - Cross-KB rank fusion (RRF) preserving each KB's final order
    - Standardized response format

    Args:
        knowledge_bases: List of KnowledgeBase instances to search
        params: Search configuration
        limit: Maximum results to return after fusion
        per_kb_limit: Optional result count requested from each KB before fusion
        max_concurrency: Max parallel KB searches (default: 5)

    Returns:
        Dict with keys: results, total_results, search_metadata
    """
    start_time = time.monotonic()
    result_limit = limit if limit is not None else params.top_k
    query = params.query
    search_type = _search_type_value(params)

    if not knowledge_bases:
        return {
            "results": [],
            "total_results": 0,
            "search_metadata": build_search_contract_metadata(
                query=query,
                search_type=search_type,
                limit=result_limit,
                similarity_threshold=params.similarity_threshold,
                multi_kb=True,
                processing_time_ms=0,
                knowledge_bases_searched=[],
                truncated=False,
            ),
        }

    per_kb_errors: list[dict[str, Any]] = []

    # Fetch 2x per KB to give cross-KB merging more candidates
    effective_per_kb_limit = per_kb_limit or result_limit * 2
    search_params = replace(params, top_k=effective_per_kb_limit)
    # Surrounding-chunk expansion is a final-stage concern: disable it for the
    # per-KB searches so neighbor chunks never enter cross-KB fusion, then
    # expand the fused winners once below.
    if params.enable_surrounding_chunks:
        search_params = replace(search_params, enable_surrounding_chunks=False, neighboring_chunks_count=0)
    processing_kb = knowledge_bases[0]
    # Shared query preparation runs ONCE for the whole fan-out — including for
    # cold KBs. It only needs the query rewriter / pipeline (ServiceRegistry)
    # and the lazily created shared embedder, none of which require KB
    # initialization; cold KBs still initialize independently inside their
    # bounded search tasks, and retrieval never loads source content here.
    # The hasattr guards keep partial KB stand-ins (tests) on the
    # per-KB-processing path.
    can_precompute_queries = hasattr(processing_kb, "query_rewriter") and (
        search_type == "keyword" or hasattr(processing_kb, "embedder")
    )
    if can_precompute_queries:
        phase_started = time.monotonic()
        processed_query, precomputed_queries = await QueryProcessor(processing_kb).process_query(search_params)
        log_retrieval_phase("query_processing", phase_started, query_count=len(precomputed_queries))
        precomputed_embeddings: dict[str, list[float]] | None = None
        shared_embedder = None
        if search_type != "keyword":
            shared_embedder = processing_kb.embedder
        if shared_embedder is not None and _all_kbs_share_embedder(knowledge_bases, shared_embedder):
            phase_started = time.monotonic()
            embeddings = list(await shared_embedder.embed_queries(precomputed_queries))
            log_retrieval_phase("query_embedding", phase_started, query_count=len(precomputed_queries))
            if len(embeddings) != len(precomputed_queries):
                raise ValueError("Precomputed query embedding count does not match query count")
            precomputed_embeddings = {}
            # NB: do not name the loop variable ``query`` — that would rebind
            # the user query used by the per-KB searches and metadata below.
            for variant, embedding in zip(precomputed_queries, embeddings, strict=True):
                if embedding is None:
                    raise ValueError(f"Missing precomputed embedding for query {variant!r}")
                precomputed_embeddings[variant] = embedding
        search_params = replace(
            search_params,
            precomputed_queries=precomputed_queries,
            precomputed_query_embeddings=precomputed_embeddings,
            precomputed_primary_query=processed_query.processed_query,
        )

    # Track per-KB results and errors. Source ingestion and refresh state do
    # not gate retrieval: every KB passed here is already an active,
    # published resource, and refreshes preserve its last published index.
    per_kb_timings: list[dict[str, Any]] = []
    semaphore = asyncio.Semaphore(max_concurrency)

    async def search_single_kb(kb: KnowledgeBase) -> tuple[str, list[Document], float]:
        """Search a single KB with timeout and error handling."""
        async with semaphore:
            kb_start = time.monotonic()
            kb_timeout = _get_kb_search_timeout()
            try:

                async def _initialize_and_search() -> list[Document]:
                    if not kb._initialized:
                        phase_started = time.monotonic()
                        await kb.initialize(load_source=False)
                        log_retrieval_phase("kb_initialize", phase_started, kb_id=str(kb.id))
                    phase_started = time.monotonic()
                    documents = await kb.search(query=query, params=search_params)
                    log_retrieval_phase("kb_search", phase_started, kb_id=str(kb.id))
                    return documents

                # ``asyncio.wait_for`` is the timeout boundary — ``kb.search``
                # itself doesn't accept a timeout kwarg.
                results = await asyncio.wait_for(_initialize_and_search(), timeout=kb_timeout)
                for document in results:
                    document.metadata["kb_id"] = str(kb.id)
                    document.metadata["kb_name"] = kb.name

                duration_ms = round((time.monotonic() - kb_start) * 1000, 2)
                return kb.name, results, duration_ms

            except asyncio.TimeoutError:
                if len(knowledge_bases) == 1:
                    raise asyncio.TimeoutError(f"Search timed out after {kb_timeout}s") from None
                duration_ms = round((time.monotonic() - kb_start) * 1000, 2)
                per_kb_errors.append(
                    {
                        "kb_id": kb.id,
                        "kb_name": kb.name,
                        "error": "timeout",
                        "message": f"Search exceeded {kb_timeout}s",
                    }
                )
                logger.warning(f"KB '{kb.name}' search timed out after {kb_timeout}s")
                return kb.name, [], duration_ms

            except Exception as e:  # noqa: BLE001 — per-KB search isolation; one KB failure shouldn't fail all
                if len(knowledge_bases) == 1:
                    raise
                duration_ms = round((time.monotonic() - kb_start) * 1000, 2)
                safe_message = redact_text(str(e))[:500]
                per_kb_errors.append(
                    {
                        "kb_id": kb.id,
                        "kb_name": kb.name,
                        "error": type(e).__name__,
                        "message": safe_message,
                    }
                )
                logger.warning(
                    f"Error searching KB '{kb.name}': {safe_message}",
                    event="kb_search.partial_failure",
                    data={"kb_id": str(kb.id), "error_type": type(e).__name__},
                )
                return kb.name, [], duration_ms

    # Search all KBs in parallel
    search_tasks = [search_single_kb(kb) for kb in knowledge_bases]
    per_kb_results = await asyncio.gather(*search_tasks)

    # Record timings
    for kb_name, docs, duration_ms in per_kb_results:
        per_kb_timings.append(
            {
                "kb_name": kb_name,
                "duration_ms": duration_ms,
                "result_count": len(docs),
            }
        )

    # Prepare results for fusion (only KBs with results)
    fusion_input: list[tuple[str, list[Document]]] = [(kb_name, docs) for kb_name, docs, _ in per_kb_results if docs]
    kb_names_searched = [kb.name for kb in knowledge_bases]

    if not fusion_input:
        if per_kb_errors and len(per_kb_errors) >= len(knowledge_bases):
            # Every selected KB failed — do not soft-succeed as "no evidence".
            if all(error.get("error") == "timeout" for error in per_kb_errors):
                raise asyncio.TimeoutError(f"All {len(per_kb_errors)} knowledge base searches timed out")
            messages = "; ".join(
                f"{error.get('kb_name', error.get('kb_id', 'kb'))}: {error.get('message', error.get('error'))}"
                for error in per_kb_errors
            )
            raise RuntimeError(f"All {len(per_kb_errors)} knowledge base searches failed: {messages}")
        return {
            "results": [],
            "total_results": 0,
            "search_metadata": build_search_contract_metadata(
                query=query,
                search_type=search_type,
                limit=result_limit,
                similarity_threshold=params.similarity_threshold,
                multi_kb=True,
                processing_time_ms=round((time.monotonic() - start_time) * 1000, 2),
                knowledge_bases_searched=kb_names_searched,
                errors=per_kb_errors,
                kb_timings=per_kb_timings,
                truncated=False,
            ),
        }

    # Fuse cross-KB results by per-KB rank (RRF) — raw relevance scores are
    # not commensurate across heterogeneous KBs. Each KB's list is already in
    # its final order; RRF preserves that order for a single KB.
    fused_documents = fuse_cross_kb_results(fusion_input, k=params.rrf_k)

    # Limit results
    final_documents = fused_documents[:result_limit]

    # Final stage: attach surrounding chunks to the fused winners only, so
    # neighbors never influence fusion ranking. The result list can exceed
    # ``result_limit`` by the attached neighbors (marked ``is_context_chunk``).
    if params.enable_surrounding_chunks and params.neighboring_chunks_count > 0 and final_documents:
        final_documents = await _expand_final_documents(
            final_documents,
            knowledge_bases=knowledge_bases,
            window=params.neighboring_chunks_count,
        )

    # Format results for response
    formatted_results = _format_search_results(final_documents, knowledge_bases)

    advanced_features: dict[str, Any] = {
        "query_rewrite": params.enable_query_rewrite,
        "query_expansion": params.enable_query_expansion,
        "hyde": params.enable_hyde,
        "surrounding_chunks": params.enable_surrounding_chunks,
        "neighboring_chunks_count": params.neighboring_chunks_count if params.enable_surrounding_chunks else 0,
        "enable_mmr": params.enable_mmr and search_type == "semantic",
        "mmr_lambda": params.mmr_lambda,
    }

    # Surface LLM-dependent processor skips so callers see silent no-ops.
    # The orchestrator skips query_rewrite/hyde/query_expansion when
    # ServiceRegistry has no "llm_service" registered; check here so the
    # signal is visible in the multi-KB response without inspecting each
    # underlying SearchResponse.debug_info.
    from framework.services.service_registry import ServiceRegistry

    if not ServiceRegistry.has("llm_service"):
        skipped: list[str] = []
        if params.enable_query_rewrite:
            skipped.append("query_rewrite")
        if params.enable_hyde:
            skipped.append("hyde")
        if params.enable_query_expansion:
            skipped.append("query_expansion")
        if skipped:
            advanced_features["llm_processors_skipped"] = {
                "reason": "no_llm_service",
                "requested": skipped,
            }

    return {
        "results": formatted_results,
        "total_results": len(formatted_results),
        "search_metadata": build_search_contract_metadata(
            query=query,
            search_type=search_type,
            limit=result_limit,
            similarity_threshold=params.similarity_threshold,
            multi_kb=True,
            per_kb_limit=effective_per_kb_limit,
            advanced_features=advanced_features,
            processing_time_ms=round((time.monotonic() - start_time) * 1000, 2),
            knowledge_bases_searched=kb_names_searched,
            errors=per_kb_errors if per_kb_errors else None,
            kb_timings=per_kb_timings,
            truncated=len(fused_documents) > result_limit,
        ),
    }


class _PrefetchedNeighbourChunks:
    """A ``ChunkFetcher`` over the already fetched chunk windows of one KB's vector store."""

    def __init__(self, vector_kb_id: str, fetched: dict[tuple[str, str], list[Document]]) -> None:
        self._kb_id = vector_kb_id
        self._fetched = fetched

    async def fetch_neighbor_chunks_batch(self, requests: list[tuple[str, int, int]]) -> dict[str, list[Document]]:
        return {
            document_id: self._fetched[(self._kb_id, document_id)]
            for document_id, _center, _window in requests
            if (self._kb_id, document_id) in self._fetched
        }


async def _expand_final_documents(
    documents: list[Document],
    *,
    knowledge_bases: list[KnowledgeBase],
    window: int,
) -> list[Document]:
    """Attach surrounding chunks to the fused winners of every KB with one batched fetch.

    Neighbour chunks never influence fusion ranking: they are attached to the
    winners only. The windows of all KBs are read in a single round trip, then
    each KB's winners are expanded from that prefetched set, in fused order.
    """
    from framework.knowledge.mixins.context_expansion import expand_final_results
    from framework.knowledge.vectordb.pgvector_db import fetch_neighbor_chunks_across_kbs

    kb_by_id = {str(kb.id): kb for kb in knowledge_bases}
    grouped: dict[str, list[Document]] = {}
    for doc in documents:
        grouped.setdefault(str(doc.metadata["kb_id"]), []).append(doc)
    requests = [
        (kb_by_id[kb_id].vector_db, doc.metadata["document_id"], int(doc.metadata.get("chunk_index", 0) or 0), window)
        for kb_id, docs in grouped.items()
        for doc in docs
        if doc.metadata.get("document_id")
    ]
    phase_started = time.monotonic()
    fetched = await fetch_neighbor_chunks_across_kbs(requests)
    log_retrieval_phase("neighbour_fetch", phase_started, kb_count=len(grouped), window_count=len(requests))

    expanded_documents: list[Document] = []
    for kb_id, docs in grouped.items():
        kb = kb_by_id[kb_id]
        prefetched = _PrefetchedNeighbourChunks(kb.vector_db.kb_id, fetched)
        expanded = await expand_final_results(docs, window, prefetched)
        for doc in expanded:
            # Fetched neighbor chunks carry no fusion metadata; stamp the
            # KB provenance their primary already has.
            doc.metadata.setdefault("kb_id", kb_id)
            doc.metadata.setdefault("kb_name", kb.name)
        expanded_documents.extend(expanded)
    return expanded_documents


def _format_search_results(
    documents: list[Document],
    knowledge_bases: list[KnowledgeBase],
) -> list[dict[str, Any]]:
    """
    Format documents into the standard search result shape.

    Output matches the structure expected by RetrievalResult and API responses.
    """
    kb_by_id = {str(kb.id): kb for kb in knowledge_bases}

    formatted = []
    for i, doc in enumerate(documents):
        metadata = doc.metadata or {}

        content = getattr(doc, "content", "")
        source_file = metadata.get("source_file") or metadata.get("filename") or "unknown"
        score = metadata.get("rrf_score", metadata.get("score", 0.0))
        stored_chunk_index = metadata.get("chunk_number")
        if stored_chunk_index is None:
            stored_chunk_index = metadata.get("chunk_index")
        # The loop index is only a presentation fallback. It is not a stored
        # chunk identity and must never be embedded in a citation locator.
        canonical_chunk_index = explicit_chunk_index(stored_chunk_index)
        chunk_index = canonical_chunk_index if canonical_chunk_index is not None else i

        kb_id = metadata.get("kb_id")
        if kb_id is None:
            raise ValueError(f"Search result {doc.id!r} is missing stamped kb_id")
        matching_kb = kb_by_id.get(str(kb_id))
        if matching_kb is None:
            raise ValueError(f"Search result {doc.id!r} references unknown kb_id {kb_id!r}")
        kb_name = metadata.get("kb_name", matching_kb.name)

        document_id = metadata.get("document_id") or metadata.get("doc_id") or ""

        stored_chunk_id = getattr(doc, "id", None)
        chunk_id = stored_chunk_id or f"doc_{i}"
        citation_id = build_kb_chunk_locator(kb_id, stored_chunk_id, canonical_chunk_index)
        chunk_metadata = dict(metadata)
        adapter_fts_rank = chunk_metadata.get("fts_rank")
        legacy_lexical_rank = chunk_metadata.get("lexical_rank")
        # fts_rank is an adapter-internal name; public retrieval payloads use
        # the explicit bm25_score component instead.
        chunk_metadata.pop("fts_rank", None)
        chunk_metadata.pop("lexical_rank", None)
        bm25_score = chunk_metadata.get("bm25_score")
        if bm25_score is None:
            bm25_score = legacy_lexical_rank
        if bm25_score is None:
            bm25_score = adapter_fts_rank
        if bm25_score is not None:
            chunk_metadata["bm25_score"] = bm25_score
        chunk_metadata["score_kind"] = "rrf"
        if kb_id:
            chunk_metadata["kb_id"] = kb_id
        if document_id:
            chunk_metadata["document_id"] = document_id
        if citation_id:
            chunk_metadata["citation_id"] = citation_id

        chunk: dict[str, Any] = {
            "id": chunk_id,
            "content": content,
            "metadata": chunk_metadata,
            "source_file": source_file,
            "chunk_index": chunk_index,
            "score_kind": "rrf",
            "char_count": len(content),
            "word_count": len(content.split()),
        }
        for score_key in ("semantic_score", "rrf_score"):
            if score_key in metadata:
                chunk[score_key] = metadata[score_key]
        if bm25_score is not None:
            chunk["bm25_score"] = bm25_score
        # Only emit source locators when both identities are present so the LLM
        # never sees an invalid ``kb:///`` path.
        if kb_id and document_id:
            chunk["source"] = build_kb_document_locator(kb_id, document_id)
            if document_viewer_is_addressable(
                {
                    **metadata,
                    "source_file": source_file,
                    "document_id": document_id,
                },
                default_source_type=getattr(matching_kb, "source_type", None),
            ):
                chunk["viewer_locator"] = build_knowledge_base_viewer_locator(str(kb_id), str(document_id))
        if kb_id:
            chunk["kb_id"] = kb_id
        if document_id:
            chunk["document_id"] = document_id
        if citation_id:
            chunk["citation_id"] = citation_id

        formatted.append(
            {
                "kb_id": kb_id,
                "kb_name": kb_name or "",
                "kb_source_type": matching_kb.source_type,
                "chunk": chunk,
                "score": float(score),
            }
        )

    # Deterministic sort: score desc, chunk id asc
    formatted.sort(key=lambda x: (-x["score"], x["chunk"]["id"]))
    return formatted


_CONTEXT_CHUNK_FIELDS = ("id", "content", "chunk_index", "citation_id", "source", "document_id", "kb_id")


def _context_chunk_record(chunk: dict[str, Any]) -> dict[str, Any]:
    """The part of a neighbour its readers use: text, identity, citation and section path.

    Document-level metadata already rides on the hit it is nested under, and a
    flat record keeps the nested neighbour within the depth tool outputs are
    serialized to.
    """
    record = {field: chunk[field] for field in _CONTEXT_CHUNK_FIELDS if field in chunk}
    section = chunk_section(chunk["metadata"])
    if section is not None:
        record["section"] = section
    return record


def nest_context_chunks(search_result: dict[str, Any], *, window: int) -> dict[str, Any]:
    """Return ``search_result`` with each expanded neighbour nested under its hit.

    Surrounding-chunk expansion appends neighbours to the result list as
    separate entries marked ``is_context_chunk``. A caller whose readers list
    only the chunks the search matched -- the retrieval tool's result card and
    citation lookups -- nests each neighbour under the nearest hit of the same
    document, as ``chunk.context_chunks`` in document order, so ``results``
    and ``total_results`` keep describing the hits.
    """
    hits: list[dict[str, Any]] = []
    neighbours: list[dict[str, Any]] = []
    for result in search_result["results"]:
        chunk = result["chunk"]
        if chunk["metadata"].get("is_context_chunk") is True:
            neighbours.append(chunk)
        else:
            hits.append({**result, "chunk": {**chunk}})
    for neighbour in neighbours:
        record = _context_chunk_record(neighbour)
        owners = [
            hit
            for hit in hits
            if hit["kb_id"] == neighbour["kb_id"]
            and hit["chunk"].get("document_id") == neighbour.get("document_id")
            and abs(hit["chunk"]["chunk_index"] - neighbour["chunk_index"]) <= window
        ]
        if not owners:
            raise ValueError(f"Context chunk {neighbour['id']!r} has no hit within {window} chunks of it")
        owner = min(owners, key=lambda hit: abs(hit["chunk"]["chunk_index"] - neighbour["chunk_index"]))
        owner["chunk"].setdefault("context_chunks", []).append(record)
    for hit in hits:
        if "context_chunks" in hit["chunk"]:
            hit["chunk"]["context_chunks"].sort(key=lambda chunk: chunk["chunk_index"])
    return {**search_result, "results": hits, "total_results": len(hits)}
