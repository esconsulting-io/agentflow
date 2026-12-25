"""
Knowledge-base search: one ranked result set over any number of knowledge bases.

``search_knowledge_bases`` is the single search path. The retrieval tool and both search
endpoints use it, through ``search_multiple_kbs`` for the formatted multi-KB response.
"""

import asyncio
import contextlib
from dataclasses import dataclass
import time
from typing import Any, Literal, cast

from agentflow_core.citations.citation_locator import (
    build_kb_chunk_locator,
    build_kb_document_locator,
    explicit_chunk_index,
)
from agentflow_core.citations.document_source import (
    build_knowledge_base_viewer_locator,
    document_viewer_is_addressable,
)
from agentflow_core.citations.kb_search_model_view import chunk_section
from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.execution.scoped_runtime import (
    runtime_denied_managed_file_document_ids,
    runtime_denied_managed_file_names,
    runtime_managed_file_is_enabled,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.base import Document
from agentflow_core.knowledge.constants import RERANKER_EXPANSION_FACTOR
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge.mixins.context_expansion import expand_final_results
from agentflow_core.knowledge.mixins.result_fusion import maximal_marginal_relevance, reciprocal_rank_fusion
from agentflow_core.knowledge.mixins.scoring import apply_freshness_boost
from agentflow_core.knowledge.query_processing import search_queries
from agentflow_core.knowledge.rerankers.litellm_reranker import LiteLLMReranker as Reranker
from agentflow_core.knowledge.search_contract import build_search_contract_metadata
from agentflow_core.knowledge.search_models import SearchParams, SearchType
from agentflow_core.knowledge.vectordb.pgvector_db import (
    ChunkSearchTarget,
    fetch_chunk_embeddings,
    fetch_neighbor_chunks_across_kbs,
    search_chunks,
)
from agentflow_core.knowledge_errors import SearchError
from agentflow_core.llm.embedding_dimensions import EmbeddingDimensionError, require_storable_dimension
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.llmobs import (
    annotate_llmobs_span,
    mark_llmobs_span_error,
    resolve_ml_app,
    start_llmobs_span,
)
from agentflow_core.observability.metrics import MetricsClient
from agentflow_core.observability.tracing import start_span
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.async_tasks import bounded_gather

logger = get_logger()


@dataclass(frozen=True)
class KnowledgeSearch:
    """The final ranked documents (with any attached neighbour chunks) of one search.

    ``searched`` are the KBs whose chunks were ranked, ``errors`` describes each selected KB that could not be
    searched, ``truncated`` is true when more candidates matched than ``limit`` kept, and ``list_depth`` is the
    number of chunks each ranked list was cut to before fusion.
    """

    documents: list[Document]
    searched: list[KnowledgeBase]
    errors: list[dict[str, Any]]
    truncated: bool
    list_depth: int


async def _require_searchable(kb: KnowledgeBase) -> None:
    """Open the KB's stored index and fail unless it is current and its embedding model is still allowed."""
    if not kb._initialized:
        await kb.initialize()
    await kb._require_allowed_embedding_model()
    if kb._index_stale:
        raise SearchError(
            message="Knowledge base index is out of date or incomplete. Update this knowledge base before searching.",
            kb_name=kb.name,
            retryable=False,
        )


def _without_failures(
    knowledge_bases: list[KnowledgeBase], outcomes: list[Any], errors: list[dict[str, Any]]
) -> list[KnowledgeBase]:
    """The KBs whose outcome is not an exception; each failed KB adds an error entry to ``errors``.

    A selection where every KB failed raises instead of searching nothing.
    """
    kept: list[KnowledgeBase] = []
    for kb, outcome in zip(knowledge_bases, outcomes, strict=True):
        if isinstance(outcome, asyncio.CancelledError):
            raise outcome
        if not isinstance(outcome, BaseException):
            kept.append(kb)
            continue
        safe_message = redact_text(str(outcome))[:500]
        errors.append({"kb_id": kb.id, "kb_name": kb.name, "error": type(outcome).__name__, "message": safe_message})
        logger.warning(
            f"Knowledge base '{kb.name}' cannot be searched: {safe_message}",
            event="kb_search.partial_failure",
            data={"kb_id": str(kb.id), "error_type": type(outcome).__name__},
        )
    if not kept:
        messages = "; ".join(f"{error['kb_name']}: {error['message']}" for error in errors)
        raise RuntimeError(f"All {len(errors)} knowledge base searches failed: {messages}")
    return kept


async def _embed_queries(embedder: Any, queries: list[str], *, search_type: str) -> tuple[list[float], ...]:
    """One native-width query vector per query; the storage adapter pads it once.

    A provider failure, a missing vector or a vector wider than the storage column is a ``SearchError``, so it fails
    only the KBs embedded with this model.
    """
    try:
        vectors = list(await embedder.embed_queries(queries))
    except Exception as exc:  # noqa: BLE001 — every provider failure becomes the search's typed error
        raise SearchError(message=f"Query embedding failed: {exc}", query=queries[0], search_type=search_type) from exc
    if len(vectors) != len(queries) or any(not vector for vector in vectors):
        raise SearchError(
            message="The embedder did not return one vector per query", query=queries[0], search_type=search_type
        )
    try:
        for vector in vectors:
            require_storable_dimension(len(vector), model="query embedding")
        return tuple([float(value) for value in vector] for vector in vectors)
    except EmbeddingDimensionError as exc:
        raise SearchError(
            message=f"Query embedding cannot be searched: {exc}", query=queries[0], search_type=search_type
        ) from exc


def _denied_resource_ids(
    principal: AuthenticatedPrincipal | None, kb: KnowledgeBase, params: SearchParams
) -> tuple[str, ...]:
    if principal is None:
        return tuple(params.denied_resource_ids or ())
    return tuple(
        runtime_denied_managed_file_document_ids(principal, kb_id=str(kb.id))
        + runtime_denied_managed_file_names(principal)
    )


def _is_readable(principal: AuthenticatedPrincipal | None, doc: Document) -> bool:
    metadata = doc.metadata
    return runtime_managed_file_is_enabled(
        principal,
        kb_id=str(metadata["kb_id"]),
        document_id=metadata["document_id"],
        resource_name=metadata.get("filename") or metadata["source_file"],
    )


async def _rerank(
    candidates: list[Document],
    *,
    query: str,
    kb_by_id: dict[str, KnowledgeBase],
    limit: int,
    keep_all: bool,
) -> list[Document]:
    """Rerank each KB's candidates with that KB's reranker, inside the positions those candidates hold.

    Candidates of KBs sharing a reranker model are reranked together; candidates of a KB without a reranker keep
    their place. A reranker returns at most ``max(limit, reranker_top_n)`` documents (all of them when
    ``keep_all``), so the positions of the candidates it drops are removed. Model groups run with bounded
    concurrency; started calls settle before a provider failure or caller cancellation leaves the search.
    """
    positions_by_model: dict[str, list[int]] = {}
    for position, doc in enumerate(candidates):
        model = kb_by_id[doc.metadata["kb_id"]].reranker_model
        if model:
            positions_by_model.setdefault(model, []).append(position)

    async def rerank_group(positions: list[int]) -> list[Document]:
        group_kbs = {kb_by_id[candidates[position].metadata["kb_id"]] for position in positions}
        reranker = cast(Reranker, next(iter(group_kbs)).reranker)
        top_n = len(positions) if keep_all else max(limit, *(kb.reranker_top_n for kb in group_kbs))
        return await reranker.rerank(query, [candidates[position] for position in positions], top_n=top_n)

    reranked_groups = await bounded_gather(*(rerank_group(positions) for positions in positions_by_model.values()))
    slots: list[Document | None] = list(candidates)
    for positions, reranked in zip(positions_by_model.values(), reranked_groups, strict=True):
        for index, position in enumerate(positions):
            slots[position] = reranked[index] if index < len(reranked) else None
    return [doc for doc in slots if doc is not None]


async def _embed_search_queries(
    searchable: list[KnowledgeBase],
    queries: list[str],
    *,
    params: SearchParams,
    search_type: str,
    isolate: bool,
    errors: list[dict[str, Any]],
) -> tuple[list[KnowledgeBase], dict[str, tuple[list[float], ...]]]:
    """Embed the queries once per embedding model; KBs whose model fails drop out when ``isolate``."""
    embeddings_by_kb: dict[str, tuple[list[float], ...]] = {}
    if search_type == "semantic" or (search_type == "hybrid" and params.alpha != 0.0):
        embedders = {kb.embedding_model: kb.embedder for kb in searchable}
        embedded = dict(
            zip(
                embedders,
                await bounded_gather(
                    *(_embed_queries(embedder, queries, search_type=search_type) for embedder in embedders.values()),
                    return_exceptions=isolate,
                ),
                strict=True,
            )
        )
        searchable = _without_failures(searchable, [embedded[kb.embedding_model] for kb in searchable], errors)
        embeddings_by_kb = {
            str(kb.id): cast(tuple[list[float], ...], embedded[kb.embedding_model]) for kb in searchable
        }
    return searchable, embeddings_by_kb


def _chunk_search_targets(
    searchable: list[KnowledgeBase],
    embeddings_by_kb: dict[str, tuple[list[float], ...]],
    *,
    principal: AuthenticatedPrincipal | None,
    params: SearchParams,
) -> list[ChunkSearchTarget]:
    """One ``search_chunks`` target per KB: its embeddings, vector-field weights, denials and text-search config."""
    return [
        ChunkSearchTarget(
            kb_id=kb.vector_db.kb_id,
            embedding_space=kb.embedding_model,
            query_embeddings=embeddings_by_kb.get(str(kb.id), ()),
            vector_fields=tuple(kb.vector_db.additional_vector_fields),
            title_alpha=params.title_alpha if params.title_alpha is not None else kb.default_title_alpha,
            field_alphas={**params.field_alphas} if params.field_alphas is not None else {**kb.default_field_alphas},
            denied_resource_ids=_denied_resource_ids(principal, kb, params),
            text_search_config=kb.text_search_config,
        )
        for kb in searchable
    ]


def _fused_candidates(
    ranked_lists: list[tuple[Literal["semantic", "keyword"], list[tuple[Document, float]]]],
    *,
    params: SearchParams,
    search_type: str,
    kb_by_storage_id: dict[str, KnowledgeBase],
    principal: AuthenticatedPrincipal | None,
) -> list[Document]:
    """Apply freshness decay, fuse the ranked lists by RRF, label each document's KB and keep the readable ones."""
    if params.freshness_boost:
        half_life = cast(float, params.freshness_half_life_days)
        ranked_lists = [
            (branch, sorted(apply_freshness_boost(results, half_life), key=lambda item: (-item[1], item[0].id)))
            for branch, results in ranked_lists
        ]
    weights = {"semantic": params.alpha, "keyword": 1.0 - params.alpha} if search_type == "hybrid" else None
    fused = reciprocal_rank_fusion(
        [(branch, weights[branch] if weights else 1.0, results) for branch, results in ranked_lists],
        k=params.rrf_k,
    )
    raw_scores = {doc.id: score for doc, score in ranked_lists[0][1]} if len(ranked_lists) == 1 else None
    candidates: list[Document] = []
    for doc, rrf_score in fused:
        kb = kb_by_storage_id[doc.metadata["kb_id"]]
        doc.metadata["kb_id"] = str(kb.id)
        doc.metadata["kb_name"] = kb.name
        doc.metadata["score"] = raw_scores[doc.id] if raw_scores is not None else rrf_score
        if principal is None or _is_readable(principal, doc):
            candidates.append(doc)
    return candidates


def _record_search_metrics(
    span: Any, searchable: list[KnowledgeBase], documents: list[Document], duration: float
) -> None:
    """Tag the search span and emit duration and result-count histograms; metrics never fail a search."""
    with contextlib.suppress(Exception):
        span.set_tag("kb.results_count", len(documents))
        span.set_metric("kb.search_duration_seconds", duration)
    with contextlib.suppress(Exception):
        metrics = MetricsClient.get()
        metric_tags = [f"kb:{kb.name}" for kb in searchable]
        metrics.histogram("kb.search_duration_seconds", duration, tags=metric_tags)
        metrics.histogram("kb.results_count", float(len(documents)), tags=metric_tags)


def _annotate_search_span(llmobs_handle: Any, documents: list[Document], *, duration: float, search_type: str) -> None:
    """Annotate the LLM-observability retrieval span with the top results."""
    with contextlib.suppress(ValueError, TypeError, RuntimeError):
        annotate_llmobs_span(
            span=llmobs_handle.span,
            output_data=[
                {
                    "id": doc.id,
                    "name": doc.metadata.get("title"),
                    "score": doc.metadata.get("score"),
                    "text": (doc.content[:500] + "...") if len(doc.content) > 500 else doc.content,
                }
                for doc in documents[:10]
            ],
            metrics={"duration_seconds": duration, "results_count": float(len(documents))},
            tags={"search_type": search_type, "results_count": str(len(documents))},
        )


async def search_knowledge_bases(
    knowledge_bases: list[KnowledgeBase],
    params: SearchParams,
    *,
    limit: int,
    candidate_limit: int | None = None,
) -> KnowledgeSearch:
    """Search ``knowledge_bases`` as one corpus and return up to ``limit`` ranked documents.

    The query is processed once (``search_queries``: rewrite, HyDE, expansion) and embedded once per embedding
    model, then every KB's chunks are ranked in one statement (``search_chunks``): one semantic and one keyword list
    per query, each ``candidate_limit`` deep (default ``2 * limit``, times ``RERANKER_EXPANSION_FACTOR`` when
    reranking). Freshness decay reorders each list, Reciprocal Rank Fusion merges them (semantic lists weighted
    ``alpha``, keyword lists ``1 - alpha``), then the optional reranker and, for semantic search, MMR choose the
    final documents. Neighbour chunks are attached last and never affect ranking.

    Each KB keeps its own embedding model, vector-field weights, reranker and the caller's access denials; KBs of
    different embedding models are ranked in separate semantic lists and merged by rank. A document's ``score`` is
    the raw list score when a single list was ranked and the RRF score otherwise, and ``rrf_score`` is always its
    fused score; a reranker's score is ``rerank_score``. The documents are in final order.

    MMR relevance is the rank percentile of the fused/reranked candidate order, on (0, 1], rather than raw cosine
    gaps. Its tradeoff therefore depends on candidate count, including within one embedding space; lambda=1
    preserves the order of candidates with stored vectors. Redundancy is measured only within one model space.
    """
    if not knowledge_bases:
        return KnowledgeSearch(documents=[], searched=[], errors=[], truncated=False, list_depth=0)
    search_type = cast(SearchType, params.search_type).value
    if params.rerank is True:
        missing = [kb.name for kb in knowledge_bases if kb.reranker is None]
        if missing:
            raise SearchError(
                message=f"rerank=True requested but these knowledge bases have no configured reranker: {missing}",
                query=params.query,
                search_type=search_type,
                retryable=False,
            )
    started = time.perf_counter()
    kb_names = [kb.name for kb in knowledge_bases]
    llmobs_handle = start_llmobs_span(
        "retrieval",
        name="kb.search",
        ml_app=resolve_ml_app("agentflow"),
        input_data=params.query,
        tags={"kb.names": ",".join(kb_names), "search_type": search_type},
    )
    try:
        with start_span("kb.search", resource=",".join(kb_names), tags={"search_type": search_type}) as span:
            # One KB that cannot be searched fails a single-KB search; in a multi-KB search it becomes an error
            # entry and the others are searched.
            isolate = len(knowledge_bases) > 1
            errors: list[dict[str, Any]] = []
            searchable = _without_failures(
                knowledge_bases,
                await bounded_gather(*(_require_searchable(kb) for kb in knowledge_bases), return_exceptions=isolate),
                errors,
            )
            prepared = await search_queries(params)
            queries = prepared.queries

            searchable, embeddings_by_kb = await _embed_search_queries(
                searchable, queries, params=params, search_type=search_type, isolate=isolate, errors=errors
            )
            kb_by_id = {str(kb.id): kb for kb in searchable}
            kb_by_storage_id = {kb.vector_db.kb_id: kb for kb in searchable}

            principal = get_auth_principal()
            similarity_threshold = params.similarity_threshold
            if similarity_threshold is None:  # SearchParams resolves the configured default at construction.
                raise RuntimeError("Search params carry no resolved similarity_threshold")
            reranking = params.rerank is not False and any(kb.reranker is not None for kb in searchable)
            depth = (candidate_limit or limit * 2) * (RERANKER_EXPANSION_FACTOR if reranking else 1)
            ranked_lists = await search_chunks(
                _chunk_search_targets(searchable, embeddings_by_kb, principal=principal, params=params),
                queries=queries,
                search_type=search_type,
                alpha=params.alpha,
                limit=depth,
                threshold=similarity_threshold if search_type != "keyword" else 0.0,
                metadata_filters=params.metadata_filters,
            )
            candidates = _fused_candidates(
                ranked_lists,
                params=params,
                search_type=search_type,
                kb_by_storage_id=kb_by_storage_id,
                principal=principal,
            )

            truncated = len(candidates) > limit
            use_mmr = params.enable_mmr and search_type == "semantic"
            if reranking and candidates:
                candidates = await _rerank(
                    candidates[: limit * RERANKER_EXPANSION_FACTOR],
                    query=prepared.primary,
                    kb_by_id=kb_by_id,
                    limit=limit,
                    keep_all=use_mmr,
                )
            if use_mmr and candidates:
                candidate_count = len(candidates)
                candidates = maximal_marginal_relevance(
                    [(doc, (candidate_count - rank) / candidate_count) for rank, doc in enumerate(candidates)],
                    await fetch_chunk_embeddings([doc.id for doc in candidates]),
                    {doc.id: kb_by_id[doc.metadata["kb_id"]].embedding_model for doc in candidates},
                    lambda_param=params.mmr_lambda,
                    top_k=limit,
                )
            documents = candidates[:limit]

            if params.enable_surrounding_chunks and params.neighboring_chunks_count > 0 and documents:
                documents = await _expand_final_documents(
                    documents, knowledge_bases=searchable, window=params.neighboring_chunks_count
                )

            duration = time.perf_counter() - started
            _record_search_metrics(span, searchable, documents, duration)
        if llmobs_handle is not None:
            _annotate_search_span(llmobs_handle, documents, duration=duration, search_type=search_type)
        return KnowledgeSearch(
            documents=documents, searched=searchable, errors=errors, truncated=truncated, list_depth=depth
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — record the failure on the retrieval span, then re-raise it
        if llmobs_handle is not None:
            mark_llmobs_span_error(span=llmobs_handle.span, error_type=type(exc).__name__, error_message=str(exc))
        raise
    finally:
        if llmobs_handle is not None:
            with contextlib.suppress(Exception):
                llmobs_handle.close()


async def search_multiple_kbs(
    *,
    knowledge_bases: list[KnowledgeBase],
    params: SearchParams,
    limit: int | None = None,
    per_kb_limit: int | None = None,
) -> dict[str, Any]:
    """Search ``knowledge_bases`` and return the fused results in the standard multi-KB response shape.

    ``per_kb_limit`` is the depth of each ranked list before fusion (``search_knowledge_bases``'s
    ``candidate_limit``). Returns ``results``, ``total_results`` and ``search_metadata``.
    """
    start_time = time.monotonic()
    result_limit = limit if limit is not None else params.top_k
    search_type = cast(SearchType, params.search_type).value
    candidate_limit = per_kb_limit or result_limit * 2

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
                processing_time_ms=0,
                knowledge_bases_searched=[],
                truncated=False,
            ),
        }

    search = await search_knowledge_bases(knowledge_bases, params, limit=result_limit, candidate_limit=candidate_limit)
    formatted_results = _format_search_results(search.documents, search.searched)
    result_counts = {kb.name: 0 for kb in search.searched}
    for result in formatted_results:
        if not result["chunk"]["metadata"].get("is_context_chunk"):
            result_counts[result["kb_name"]] += 1
    processing_time_ms = round((time.monotonic() - start_time) * 1000, 2)
    advanced_features: dict[str, Any] = {
        "query_rewrite": params.enable_query_rewrite,
        "query_expansion": params.enable_query_expansion,
        "hyde": params.enable_hyde,
        "surrounding_chunks": params.enable_surrounding_chunks,
        "neighboring_chunks_count": params.neighboring_chunks_count if params.enable_surrounding_chunks else 0,
        "enable_mmr": params.enable_mmr and search_type == "semantic",
        "mmr_lambda": params.mmr_lambda,
    }
    return {
        "results": formatted_results,
        "total_results": len(formatted_results),
        "search_metadata": build_search_contract_metadata(
            query=params.query,
            search_type=search_type,
            limit=result_limit,
            similarity_threshold=params.similarity_threshold,
            multi_kb=True,
            # The depth each ranked list was actually cut to: the requested depth, tripled when reranking.
            per_kb_limit=search.list_depth,
            advanced_features=advanced_features,
            processing_time_ms=processing_time_ms,
            knowledge_bases_searched=[kb.name for kb in search.searched],
            errors=search.errors or None,
            # One statement ranks every KB, so there is no per-KB duration; processing_time_ms is the search's.
            kb_timings=[{"kb_name": name, "result_count": count} for name, count in result_counts.items()],
            truncated=search.truncated,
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

    kb_by_id = {str(kb.id): kb for kb in knowledge_bases}
    grouped: dict[str, list[Document]] = {}
    for doc in documents:
        grouped.setdefault(str(doc.metadata["kb_id"]), []).append(doc)
    requests = [
        (kb_by_id[kb_id].vector_db.kb_id, doc.metadata["document_id"], doc.metadata["chunk_index"], window)
        for kb_id, docs in grouped.items()
        for doc in docs
    ]
    fetched = await fetch_neighbor_chunks_across_kbs(requests)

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
    winner_ids = {doc.id for doc in documents}
    return documents + [doc for doc in expanded_documents if doc.id not in winner_ids]


def _format_search_results(
    documents: list[Document],
    knowledge_bases: list[KnowledgeBase],
) -> list[dict[str, Any]]:
    """
    Format documents, in their final order, into the standard search result shape.

    Output matches the structure expected by RetrievalResult and API responses.
    """
    kb_by_id = {str(kb.id): kb for kb in knowledge_bases}

    formatted = []
    for i, doc in enumerate(documents):
        metadata = doc.metadata or {}

        content = getattr(doc, "content", "")
        source_file = metadata.get("source_file") or metadata.get("filename") or "unknown"
        score = metadata.get("rrf_score", metadata.get("score", 0.0))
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

        document_id = metadata.get("document_id")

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
                "kb_name": kb_name,
                "kb_source_type": matching_kb.source_type,
                "chunk": chunk,
                "score": float(score),
            }
        )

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
