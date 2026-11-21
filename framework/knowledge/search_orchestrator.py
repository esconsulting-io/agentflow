"""
Search orchestrator for managing complex search workflows.

This module breaks down the massive KnowledgeBase.search() method into
smaller, focused components that each handle a specific responsibility.
"""

import asyncio
import time
from typing import TYPE_CHECKING, Any, cast

from framework.knowledge.base import Document

if TYPE_CHECKING:
    from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.constants import RERANKER_EXPANSION_FACTOR
from framework.knowledge.exceptions import SearchError, SearchTimeoutError
from framework.knowledge.search_models import (
    ProcessedQuery,
    ResultSource,
    SearchParams,
    SearchResponse,
    SearchResult,
    SearchType,
)
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class QueryProcessor:
    """
    Handles all query transformation steps before search execution.

    Responsibilities:
    - Query rewriting (conversation-aware, single self-contained rewrite;
      runs BEFORE the pipeline and replaces the query)
    - Query expansion (generates N diverse alternative queries via the
      MultiQueryProcessor; each variant is searched and results are fused)
    - HyDE (Hypothetical Document Embeddings via pipeline processor)

    Pipeline processors:
    - HyDEProcessor: Generates hypothetical answer passages
    - MultiQueryProcessor: Generates alternative phrasings of the query

    Does NOT handle:
    - Search execution (use SearchExecutor)
    - Result processing, ranking, or reranking (use ResultProcessor)
    - Direct embedding generation (delegated to embedder)

    Example usage:
        processor = QueryProcessor(kb)
        processed_query, queries = await processor.process_query(request)
        # queries is a list of query strings to execute
    """

    def __init__(self, kb: "KnowledgeBase"):
        self.kb = kb

    async def process_query(self, request: SearchParams) -> tuple[ProcessedQuery, list[str]]:
        """
        Process the query through various enhancement steps.

        All query enhancement is handled through the QueryPipeline with
        dynamically enabled processors based on request flags.

        Args:
            request: Search request with query and processing options

        Returns:
            A tuple of (ProcessedQuery, List[str]) where the list contains the final query/queries to execute

        Raises:
            SearchError: If query processing fails critically
        """
        processed = ProcessedQuery(original_query=request.query, processed_query=request.query)

        # Apply query rewriting first (conversation-aware)
        rewrite_applied = False
        if request.enable_query_rewrite and not self.kb.query_rewriter:
            # User opted in but the LLM service isn't registered. Don't fail
            # the search — surface the no-op so the caller can see what
            # happened in `processing_metadata`/`SearchResponse.debug_info`
            # and (for multi-KB) `advanced_features.query_rewrite_skipped`.
            logger.warning(
                "enable_query_rewrite=True but no llm_service is registered; "
                "skipping query rewrite. Register an LLM service via "
                "ServiceRegistry.register('llm_service', ...) to enable it."
            )
            processed.add_processing_step("query_rewrite_skipped", {"reason": "no_llm_service"})
        elif await self._should_use_query_rewrite(request):
            rewritten = await self._apply_query_rewrite(
                processed.processed_query, processed, request.conversation_history
            )
            if rewritten and rewritten != processed.processed_query:
                processed.processed_query = rewritten
                rewrite_applied = True

        # All other enhancements go through the pipeline
        queries = await self._apply_pipeline_processing(processed.processed_query, request, processed)

        if rewrite_applied:
            # Keep the literal user query in the search set — if the rewriter
            # hallucinates, the pipeline has no fallback to true user intent.
            # Also ensure the rewritten query is present (a pipeline
            # processor with include_original=False can drop it).
            prepend: list[str] = []
            if processed.processed_query not in queries:
                prepend.append(processed.processed_query)
            if request.query not in queries and request.query not in prepend:
                prepend.append(request.query)
            if prepend:
                queries = [*prepend, *queries]

        return processed, queries

    async def _should_use_query_rewrite(self, request: SearchParams) -> bool:
        """Determine if query rewriting should be used."""
        if request.enable_query_rewrite:
            return bool(self.kb.query_rewriter)
        return False

    async def _apply_query_rewrite(
        self,
        query: str,
        processed: ProcessedQuery,
        conversation_history: list[dict[str, Any]] | None = None,
    ) -> str:
        """Apply query rewriting if available.

        `conversation_history` lets the rewriter resolve pronouns, ellipsis,
        and topical references against recent turns. When absent (no history
        available), the rewriter degrades to no-op via its own history guard.
        """
        if not self.kb.query_rewriter:
            return query

        rewritten = await self.kb.query_rewriter.rewrite(query, conversation_history)
        processed.add_processing_step("query_rewrite", {"original": query, "rewritten": rewritten})
        return rewritten

    async def _apply_pipeline_processing(
        self, query: str, request: SearchParams, processed: ProcessedQuery
    ) -> list[str]:
        """
        Apply query processing through the pipeline with dynamically enabled processors.

        This method builds a temporary pipeline with processors enabled based on
        the request flags (`enable_hyde`, `enable_query_expansion`).
        """
        from framework.knowledge.query_processors import (
            HyDEProcessor,
            MultiQueryProcessor,
            QueryPipeline,
            QueryProcessorConfig,
        )
        from framework.services.service_registry import ServiceRegistry

        # Build a pipeline with processors based on request flags
        pipeline = QueryPipeline()
        processors_added = []

        # Check if LLM service is available (required for all processors)
        has_llm_service = ServiceRegistry.has("llm_service")

        if not has_llm_service:
            opted_in: list[str] = []
            if request.enable_hyde:
                opted_in.append("hyde")
            if request.enable_query_expansion:
                opted_in.append("query_expansion")
            if opted_in:
                # The user explicitly enabled processors that need an LLM.
                # Don't fail the search — surface the no-op via processing
                # metadata so it shows up in the response debug_info.
                logger.warning(
                    f"Query enhancement processors {opted_in} were requested but no "
                    "llm_service is registered; skipping enhancement."
                )
                processed.add_processing_step(
                    "pipeline_processing_skipped",
                    {"reason": "no_llm_service", "requested": opted_in},
                )
            else:
                logger.debug("LLM service not available, skipping query enhancement processors")
            return [query]

        processor_config_overrides = request.query_processor_config or {}

        # Add HyDE processor if requested
        if request.enable_hyde:
            pipeline.add_processor(
                HyDEProcessor(
                    config=QueryProcessorConfig(
                        enabled=True,
                        parallel=True,
                        priority=40,
                        config=processor_config_overrides.get("hyde", {}),
                    )
                )
            )
            processors_added.append("hyde")

        # Add MultiQueryProcessor to generate N diverse alternative
        # queries for improved recall — the per-request "expansion" feature.
        if request.enable_query_expansion:
            pipeline.add_processor(
                MultiQueryProcessor(
                    config=QueryProcessorConfig(
                        enabled=True,
                        parallel=True,
                        priority=50,
                        config=processor_config_overrides.get("multi_query", {}),
                    )
                )
            )
            processors_added.append("multi_query")

        # If no processors were added, return original query
        if not processors_added:
            return [query]

        # Run the pipeline
        try:
            processor_results = await pipeline.process(
                query,
                processor_config=request.query_processor_config,
            )

            if processor_results:
                queries = pipeline.get_all_queries(processor_results)
                processed.add_processing_step(
                    "pipeline_processing",
                    {
                        "input_query": query,
                        "generated_queries": queries,
                        "processors_used": processors_added,
                        "processor_count": len(processor_results),
                    },
                )
                return queries if queries else [query]
            else:
                return [query]

        except Exception as e:  # noqa: BLE001 — pipeline processing is optional; degrade to original query
            logger.warning(f"Pipeline processing failed, using original query: {e}")
            return [query]


class SearchExecutor:
    """
    Handles the actual search execution across vector databases.

    Responsibilities:
    - Executing searches against the vector database (PGVector)
    - Managing search concurrency with semaphores
    - Generating query embeddings via the KB's embedder
    - Supporting semantic, keyword, and hybrid search modes
    - Applying metadata filters
    - Multi-vector search (title embeddings, field embeddings)

    Does NOT handle:
    - Query preprocessing/transformation (use QueryProcessor)
    - Result fusion, ranking, or reranking (use ResultProcessor)
    - Result format conversion to Document objects (use ResultProcessor)

    The SearchExecutor can run multiple searches in parallel for multi-query
    retrieval, with configurable concurrency limits from YAML config.

    Example usage:
        executor = SearchExecutor(kb)
        results = await executor.execute_searches(queries, request)
        # results is a list of SearchResult objects
    """

    def __init__(self, kb: "KnowledgeBase"):
        self.kb = kb

    async def execute_searches(
        self,
        queries: list[str],
        request: SearchParams,
        primary_query: str | None = None,
    ) -> tuple[list[SearchResult], list[float] | None]:
        """
        Execute searches for all queries and collect results.

        Includes semantic deduplication: near-duplicate queries (cosine > 0.95)
        are collapsed to avoid redundant embedding and search calls.

        Args:
            queries: List of processed queries to search
            request: Search request with parameters
            primary_query: Which query's embedding to return for MMR reuse.
                Defaults to `queries[0]`, but the orchestrator passes the
                rewritten query when `enable_query_rewrite` fired so MMR
                diversifies against the clarified intent rather than the
                ambiguous pre-rewrite text.

        Returns:
            Tuple of (SearchResult list, primary query embedding or None)

        Raises:
            SearchError: If all searches fail
        """
        all_results = []
        search_errors = []

        # search_type is already validated/normalized by SearchParams.__post_init__
        validated_search_type = cast(SearchType, request.search_type)
        is_keyword_only = validated_search_type.value == "keyword"

        # Reranking needs the same candidate expansion that ResultProcessor
        # preserves; otherwise the executor underfeeds the reranker.
        reranker_enabled = request.rerank is not False and bool(self.kb.reranker)
        expanded_top_k = request.get_expanded_top_k(
            RERANKER_EXPANSION_FACTOR if reranker_enabled else None,
        )

        # Concurrency control for per-query searches
        from framework.knowledge.search_config import get_performance_constant

        max_concurrency = int(get_performance_constant("max_concurrent_searches", 5))
        semaphore = asyncio.Semaphore(max_concurrency)

        embedding_cache: dict[str, list[float]] = {}
        deduplicated_queries: list[str]
        precomputed_embeddings = request.precomputed_query_embeddings

        if is_keyword_only:
            # Keyword search does not need embeddings. Keep only exact normalized
            # duplicates out of the fan-out set and avoid paying an embedding
            # call before every lexical-only search.
            seen_queries: set[str] = set()
            deduplicated_queries = []
            for query in queries:
                normalized_query = " ".join(query.casefold().split())
                if normalized_query in seen_queries:
                    continue
                seen_queries.add(normalized_query)
                deduplicated_queries.append(query)
        else:
            # Pre-embed all queries in one batched call for caching and
            # deduplication. embed_queries (not embed_documents) preserves the
            # query-side input_type for asymmetric models (Cohere, Voyage);
            # the LiteLLM impl collapses K provider round trips into one and
            # falls back to per-query only on failure.
            import numpy as np

            if precomputed_embeddings is not None:
                missing = [query for query in queries if query not in precomputed_embeddings]
                if missing:
                    raise ValueError(f"Missing precomputed embeddings for queries: {missing}")
                query_embeddings_list: list[list[float] | None] = [precomputed_embeddings[query] for query in queries]
            else:
                try:
                    query_embeddings_list = list(await self.kb.embedder.embed_queries(queries))
                except Exception as e:  # noqa: BLE001 — pre-embed for dedup; queries are re-embedded in run_single if needed
                    logger.warning(f"Failed to batch-embed queries for deduplication: {e}")
                    query_embeddings_list = [None] * len(queries)

            # Build embedding cache and semantically deduplicate queries (cosine > 0.95)
            deduplicated_queries = []
            deduplicated_embeddings: list[list[float]] = []

            for i, query in enumerate(queries):
                emb = query_embeddings_list[i] if i < len(query_embeddings_list) else None
                if emb is None:
                    # Could not embed — include anyway, will be embedded in run_single
                    deduplicated_queries.append(query)
                    continue

                embedding_cache[query] = emb

                # Check if this query is a near-duplicate of an already-included query
                is_duplicate = False
                if deduplicated_embeddings:
                    query_arr = np.array(emb)
                    query_norm = np.linalg.norm(query_arr)
                    if query_norm > 0:
                        for existing_emb in deduplicated_embeddings:
                            existing_arr = np.array(existing_emb)
                            existing_norm = np.linalg.norm(existing_arr)
                            if existing_norm > 0:
                                cosine_sim = np.dot(query_arr, existing_arr) / (query_norm * existing_norm)
                                if cosine_sim > 0.95:
                                    is_duplicate = True
                                    break

                if not is_duplicate:
                    deduplicated_queries.append(query)
                    deduplicated_embeddings.append(emb)

        if len(deduplicated_queries) < len(queries):
            logger.debug(
                f"Deduplicated {len(queries)} queries to {len(deduplicated_queries)} "
                f"(removed {len(queries) - len(deduplicated_queries)} near-duplicates)"
            )

        async def run_single(query: str) -> list[SearchResult]:
            local_results: list[SearchResult] = []
            async with semaphore:
                # Use cached embedding if available, otherwise embed
                query_embedding = embedding_cache.get(query)
                if query_embedding is None and precomputed_embeddings is not None and not is_keyword_only:
                    raise ValueError(f"Missing precomputed embedding for query {query!r}")
                if query_embedding is None and not is_keyword_only:
                    query_embedding = await self.kb.embedder.embed_query(query)

                query_results = await self._execute_single_search(
                    query,
                    query_embedding or [],
                    validated_search_type,
                    expanded_top_k,
                    request,
                )

                for doc, score in query_results:
                    result = SearchResult(
                        document=doc,
                        score=score,
                        source_query=query,
                        source_type=doc.metadata.get("source", "unknown"),
                    )
                    local_results.append(result)
            return local_results

        tasks = [run_single(q) for q in deduplicated_queries]
        per_query_results = await asyncio.gather(*tasks, return_exceptions=True)

        for result in per_query_results:
            if isinstance(result, Exception):
                search_errors.append(str(result))
                continue
            all_results.extend(result)

        if not all_results and search_errors:
            raise SearchError(
                message=f"All searches failed. Last error: {search_errors[-1]}",
                query=request.query,
                search_type=str(validated_search_type),
                kb_name=self.kb.name,
                details={"all_errors": search_errors},
            )

        # Return the embedding of the caller's designated primary query (the
        # rewritten query when rewrite fired; otherwise queries[0]). MMR needs
        # the embedding of the intent we want to diversify against.
        if is_keyword_only:
            return all_results, None

        primary_key = primary_query if primary_query in embedding_cache else (queries[0] if queries else None)
        primary_embedding = embedding_cache.get(primary_key) if primary_key else None
        return all_results, primary_embedding

    async def _execute_single_search(
        self,
        query: str,
        query_embedding: list[float],
        search_type: "SearchType",
        top_k: int,
        request: SearchParams,
    ) -> list[tuple[Document, float]]:
        """Execute a single search operation."""
        threshold = request.similarity_threshold if search_type.value != "keyword" else 0.0

        # Per-query-variant budget — deliberately below ``default_search_timeout``
        # (the ``KnowledgeBase.search`` ceiling) so a slow vector-DB query fails
        # here with a per-query error instead of the generic outer timeout.
        # Ladder documented in config/search_defaults.yaml.
        from framework.knowledge.search_config import get_performance_constant

        per_query_timeout = float(get_performance_constant("per_query_search_timeout", 15.0))

        try:
            # API verified: PGVectorDB.search() via asyncpg
            return await asyncio.wait_for(
                self.kb.vector_db.search(
                    query_embedding=query_embedding,
                    top_k=top_k,
                    threshold=threshold,
                    query=query,
                    search_type=search_type.value,
                    metadata_filters=request.get_enhanced_filters(),
                    denied_resource_ids=request.denied_resource_ids,
                    alpha=request.alpha,
                    rrf_k=request.rrf_k,
                    freshness_boost=request.freshness_boost,
                    freshness_half_life_days=request.freshness_half_life_days,
                    title_alpha=request.title_alpha if request.title_alpha is not None else self.kb.default_title_alpha,
                    field_alphas=request.field_alphas
                    if request.field_alphas is not None
                    else self.kb.default_field_alphas,
                ),
                timeout=per_query_timeout,
            )
        except asyncio.TimeoutError as e:
            raise SearchTimeoutError(
                message=f"Per-query vector search timed out after {per_query_timeout:g}s",
                query=query,
                search_type=search_type.value,
                kb_name=self.kb.name,
                details={"timeout_seconds": per_query_timeout},
            ) from e


class ResultProcessor:
    """
    Handles result processing: fusion, ranking, reranking, and formatting.

    Responsibilities:
    - Result fusion (Reciprocal Rank Fusion for multi-query results)
    - Deterministic ranking by score and document ID
    - Result limiting to requested top_k
    - Document format conversion (SearchResult -> Document with enriched metadata)
    - Reranking via configured reranker model (if enabled)

    Does NOT handle:
    - Query processing (use QueryProcessor)
    - Search execution (use SearchExecutor)
    - MMR (Maximal Marginal Relevance) - handled at KnowledgeBase level
    - Context window expansion - handled at the final result stage
      (KnowledgeBase._search_impl post-MMR; multi-KB search post-fusion)

    The ResultProcessor uses Reciprocal Rank Fusion (RRF) to combine results
    from multiple queries, with the k parameter configurable via YAML.

    Example usage:
        processor = ResultProcessor(kb)
        documents = await processor.process_results(results, request, processed_query)
        # documents is the final list of Document objects
    """

    def __init__(self, kb: "KnowledgeBase"):
        self.kb = kb

    async def process_results(
        self,
        search_results: list[SearchResult],
        request: SearchParams,
        processed_query: ProcessedQuery,
    ) -> list[Document]:
        """
        Process search results through fusion, ranking, and reranking.

        Args:
            search_results: Raw search results
            request: Original search request
            processed_query: Processed query information

        Returns:
            Final list of processed documents
        """
        if not search_results:
            return []

        # Step 1: Apply result fusion if multiple queries
        fused_results = await self._apply_result_fusion(search_results, request)

        # Step 2: Sort and limit results
        ranked_results = self._rank_and_limit_results(fused_results, request)

        # Step 3: Convert to Document format (baseline)
        documents = self._convert_to_documents(ranked_results, request)

        if self._should_rerank(request) and documents:
            from framework.knowledge.search_config import get_performance_constant

            documents = await asyncio.wait_for(
                self._apply_reranking(documents, processed_query.processed_query, request),
                timeout=float(get_performance_constant("default_reranking_timeout", 15.0)),
            )

        # Semantic MMR runs after result processing in KnowledgeBase, so keep
        # the expanded candidate pool until that stage selects the final top_k.
        return documents if self._preserve_mmr_candidates(request) else documents[: request.top_k]

    async def _apply_result_fusion(self, results: list[SearchResult], request: SearchParams) -> list[SearchResult]:
        """Apply result fusion for multiple query results using Reciprocal Rank Fusion."""
        if len({r.source_query for r in results}) <= 1:
            # Single query, no fusion needed
            return results

        from collections import defaultdict

        from framework.knowledge.mixins.result_fusion import fuse_multi_query_results

        # Group by query
        query_groups: dict[str, list[tuple[Document, float]]] = defaultdict(list)
        for result in results:
            query_groups[result.source_query].append((result.document, result.score))

        # Use canonical RRF fusion
        fused_results = fuse_multi_query_results(query_groups, k=request.rrf_k)

        # Convert back to SearchResult objects
        return [
            SearchResult(document=doc, score=score, source_query="fused", source_type=ResultSource.FUSED)
            for doc, score in fused_results
        ]

    def _rank_and_limit_results(self, results: list[SearchResult], request: SearchParams) -> list[SearchResult]:
        """Sort results by score and apply initial limiting."""

        # Deterministic sort: score desc, document id asc
        results.sort(key=lambda r: (-float(r.score or 0.0), str(getattr(r.document, "id", ""))))

        # Keep extra results for potential reranking (3x if reranker configured)
        expansion_factor = RERANKER_EXPANSION_FACTOR if self._should_rerank(request) else 1
        limit = request.top_k * expansion_factor
        if self._preserve_mmr_candidates(request):
            limit = max(limit, request.get_expanded_top_k())
        return results[:limit]

    @staticmethod
    def _preserve_mmr_candidates(request: SearchParams) -> bool:
        search_type = cast(SearchType, request.search_type)
        return request.enable_mmr and search_type.value == "semantic"

    def _should_rerank(self, request: SearchParams) -> bool:
        return request.rerank is not False and bool(self.kb.reranker)

    def _convert_to_documents(self, results: list[SearchResult], request: SearchParams) -> list[Document]:
        """Convert SearchResult objects to final Document format."""
        return [
            result.to_document(
                kb_name=self.kb.name,
                enable_surrounding_chunks=request.enable_surrounding_chunks,
            )
            for result in results
        ]

    async def _apply_reranking(self, documents: list[Document], query: str, request: SearchParams) -> list[Document]:
        """Apply reranking if reranker is available.

        ``reranker_top_n`` is a floor, not a ceiling: a caller requesting more
        than the KB default must still receive up to ``request.top_k`` results.
        The reranker's ``top_n`` is the single source of truth for the cap, so
        the returned list is not re-sliced here.
        """
        top_n = max(request.top_k, self.kb.reranker_top_n)
        if self._preserve_mmr_candidates(request):
            top_n = max(top_n, request.get_expanded_top_k(RERANKER_EXPANSION_FACTOR))
        return await self.kb.reranker.rerank(query, documents, top_n=top_n)


class SearchOrchestrator:
    """
    Orchestrates the complete search workflow using smaller, focused components.

    Components:
    - QueryProcessor: Handles all query transformation (rewriting, expansion, HyDE, multi-query)
    - SearchExecutor: Handles actual search execution against vector databases
    - ResultProcessor: Handles fusion, ranking, reranking, and document formatting

    Workflow:
    1. Query processing: Transform/expand the user query into one or more search queries
    2. Search execution: Execute searches for all queries in parallel (with concurrency limits)
    3. Result processing: Fuse, rank, rerank, and format results into final Documents

    Benefits over monolithic approach:
    - Each component has a single responsibility
    - Components can be tested independently
    - Easier to understand and maintain
    - Clear interfaces between processing stages
    - Configuration can be applied at each stage

    Example usage:
        orchestrator = SearchOrchestrator(kb)
        response = await orchestrator.search(request)
        documents = response.results
    """

    def __init__(self, kb: "KnowledgeBase"):
        self.kb = kb
        self.query_processor = QueryProcessor(kb)
        self.search_executor = SearchExecutor(kb)
        self.result_processor = ResultProcessor(kb)

    async def search(self, request: SearchParams) -> SearchResponse:
        """
        Execute a complete search workflow.

        Args:
            request: Structured search request

        Returns:
            Complete search response with results and metadata

        Raises:
            SearchError: If search fails critically
        """
        start_time = time.monotonic()

        self._validate_rerank_request(request)
        await self._ensure_initialized()

        if request.precomputed_queries is not None:
            processed_query = ProcessedQuery(
                original_query=request.query,
                processed_query=request.precomputed_primary_query or request.query,
            )
            processed_query.add_processing_step("precomputed_queries", {"count": len(request.precomputed_queries)})
            search_queries = list(request.precomputed_queries)
        else:
            processed_query, search_queries = await self.query_processor.process_query(request)

        search_results, primary_embedding = await self.search_executor.execute_searches(
            search_queries, request, primary_query=processed_query.processed_query
        )

        final_documents = await self.result_processor.process_results(search_results, request, processed_query)

        search_time = (time.monotonic() - start_time) * 1000

        response = SearchResponse(
            results=final_documents,
            total_found=len(search_results),
            search_time_ms=search_time,
            query_processing=processed_query,
            query_embedding=primary_embedding,
            processing_steps=processed_query.processing_steps,
        )

        response.add_debug_info("search_queries_count", len(search_queries))
        response.add_debug_info("raw_results_count", len(search_results))
        response.add_debug_info("kb_name", self.kb.name)

        # Surface skip reasons (if any) so callers can detect silent no-ops
        # without having to inspect processing_metadata.
        rewrite_skip_meta = processed_query.processing_metadata.get("query_rewrite_skipped")
        if rewrite_skip_meta:
            response.add_debug_info("query_rewrite_skipped", rewrite_skip_meta.get("reason"))

        pipeline_skip_meta = processed_query.processing_metadata.get("pipeline_processing_skipped")
        if pipeline_skip_meta:
            response.add_debug_info("pipeline_processing_skipped", pipeline_skip_meta)

        return response

    def _validate_rerank_request(self, request: SearchParams) -> None:
        if request.rerank is not True or self.kb.reranker:
            return
        raise SearchError(
            message="rerank=True requested but this knowledge base has no configured reranker",
            query=request.query,
            search_type=cast(SearchType, request.search_type).value,
            kb_name=self.kb.name,
            retryable=False,
        )

    async def _ensure_initialized(self):
        """Ensure the knowledge base is properly initialized."""
        if not self.kb._initialized:
            await self.kb.initialize()
