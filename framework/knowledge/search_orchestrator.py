"""
Search orchestrator for managing complex search workflows.

This module breaks down the massive KnowledgeBase.search() method into
smaller, focused components that each handle a specific responsibility.
"""

import asyncio
import time
from typing import TYPE_CHECKING

from framework.knowledge.base import Document

if TYPE_CHECKING:
    from framework.knowledge.knowledge_base import KnowledgeBase
    from framework.knowledge.search_models import SearchType
from framework.knowledge.exceptions import SearchError, log_and_handle_error
from framework.knowledge.search_models import (
    ProcessedQuery,
    SearchRequest,
    SearchResponse,
    SearchResult,
)
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry

logger = get_logger()


class QueryProcessor:
    """Handles query processing: rewriting, expansion, HyDE, etc."""

    def __init__(self, kb: "KnowledgeBase"):
        self.kb = kb

    async def process_query(
        self, request: SearchRequest
    ) -> tuple[ProcessedQuery, list[str]]:
        """
        Process the query through various enhancement steps.

        Args:
            request: Search request with query and processing options

        Returns:
            A tuple of (ProcessedQuery, List[str]) where the list contains the final query/queries to execute

        Raises:
            SearchError: If query processing fails critically
        """
        processed = ProcessedQuery(
            original_query=request.query, processed_query=request.query
        )

        try:
            # Step 1: Query rewriting
            if await self._should_use_query_rewrite(request):
                processed.processed_query = await self._apply_query_rewrite(
                    processed.processed_query, processed
                )

            # Step 2: Query expansion
            if request.enable_query_expansion:
                processed.processed_query = await self._apply_query_expansion(
                    processed.processed_query, processed
                )

            # Step 3: HyDE processing
            if request.enable_hyde:
                processed.processed_query = await self._apply_hyde(
                    request.query, processed.processed_query, processed
                )

            # Step 4: Modular query processing
            queries = await self._apply_modular_processing(
                processed.processed_query, request, processed
            )

            return processed, queries

        except Exception as e:
            # Log but don't fail - fall back to original query
            log_and_handle_error(
                e,
                {"operation": "query_processing", "original_query": request.query},
                level="warning",
            )

            processed.add_processing_step(
                "fallback", {"reason": "processing_failed", "error": str(e)}
            )

            return processed, [processed.processed_query]

    async def _should_use_query_rewrite(self, request: SearchRequest) -> bool:
        """Determine if query rewriting should be used."""
        if request.enable_query_rewrite is not None:
            return request.enable_query_rewrite and bool(self.kb.query_rewriter)
        return bool(self.kb.query_rewriter)

    async def _apply_query_rewrite(self, query: str, processed: ProcessedQuery) -> str:
        """Apply query rewriting if available."""
        if not self.kb.query_rewriter:
            return query

        try:
            rewritten = await self.kb.query_rewriter.rewrite(query, None)
            processed.add_processing_step(
                "query_rewrite", {"original": query, "rewritten": rewritten}
            )
            logger.debug(f"Query rewritten: {len(query)} -> {len(rewritten)} chars")
            return rewritten
        except Exception as e:
            logger.warning(f"Query rewriting failed: {e}")
            processed.add_processing_step("query_rewrite_failed", {"error": str(e)})
            return query

    async def _apply_query_expansion(
        self, query: str, processed: ProcessedQuery
    ) -> str:
        """Apply query expansion using LLM."""
        try:
            expanded = await self.kb._expand_query(query)
            processed.add_processing_step(
                "query_expansion", {"original": query, "expanded": expanded}
            )
            logger.debug(f"Query expanded: {len(query)} -> {len(expanded)} chars")
            return expanded
        except Exception as e:
            logger.warning(f"Query expansion failed: {e}")
            processed.add_processing_step("query_expansion_failed", {"error": str(e)})
            return query

    async def _apply_hyde(
        self, original: str, current: str, processed: ProcessedQuery
    ) -> str:
        """Apply HyDE (Hypothetical Document Embeddings) processing."""
        try:
            hyde_query = await self.kb._apply_hyde(original, current)
            processed.add_processing_step(
                "hyde", {"original": original, "current": current, "hyde": hyde_query}
            )
            logger.debug(f"HyDE applied: {len(current)} -> {len(hyde_query)} chars")
            return hyde_query
        except Exception as e:
            logger.warning(f"HyDE processing failed: {e}")
            processed.add_processing_step("hyde_failed", {"error": str(e)})
            return current

    async def _apply_modular_processing(
        self, query: str, request: SearchRequest, processed: ProcessedQuery
    ) -> list[str]:
        """Apply modular query processing to generate multiple queries."""
        use_processors = (
            request.enable_query_processors
            if request.enable_query_processors is not None
            else self.kb.enable_query_processors
        )

        if not use_processors or not self.kb.query_pipeline:
            return [query]

        try:
            logger.debug("Processing query with modular pipeline")
            processor_results = await self.kb.query_pipeline.process(
                query,
                processor_config=request.query_processor_config,
                **request.additional_params,
            )

            if processor_results:
                queries = self.kb.query_pipeline.get_all_queries(processor_results)
                processed.add_processing_step(
                    "modular_processing",
                    {
                        "input_query": query,
                        "generated_queries": queries,
                        "processor_count": len(processor_results),
                    },
                )
                logger.debug(f"Generated {len(queries)} queries from pipeline")
                return queries
            else:
                logger.debug("No results from query processors, using original query")
                return [query]

        except Exception as e:
            logger.warning(f"Modular query processing failed: {e}")
            processed.add_processing_step(
                "modular_processing_failed", {"error": str(e)}
            )
            return [query]


class SearchExecutor:
    """Handles the actual search execution across vector databases."""

    def __init__(self, kb: "KnowledgeBase"):
        self.kb = kb

    async def execute_searches(
        self, queries: list[str], request: SearchRequest
    ) -> list[SearchResult]:
        """
        Execute searches for all queries and collect results.

        Args:
            queries: List of processed queries to search
            request: Search request with parameters

        Returns:
            List of SearchResult objects

        Raises:
            SearchError: If all searches fail
        """
        all_results = []
        search_errors = []

        # Validate search type
        validated_search_type = self.kb._validate_search_type(request.search_type)

        # Calculate expanded top_k for better result quality
        expanded_top_k = request.get_expanded_top_k()

        # Concurrency control for per-query searches
        from framework.knowledge.search_config import get_performance_constant

        max_concurrency = int(get_performance_constant("max_concurrent_searches", 5))
        semaphore = asyncio.Semaphore(max_concurrency)

        async def run_single(query: str) -> list[SearchResult]:
            local_results: list[SearchResult] = []
            async with semaphore:
                try:
                    # Generate embedding for this query
                    query_embedding = await self.kb.embedder.embed_query(query)

                    # Execute search based on type
                    query_results = await self._execute_single_search(
                        query,
                        query_embedding,
                        validated_search_type,
                        expanded_top_k,
                        request,
                    )

                    # Convert to SearchResult objects
                    for doc, score in query_results:
                        result = SearchResult(
                            document=doc,
                            score=score,
                            source_query=query,
                            source_type=doc.metadata.get("source", "unknown"),
                        )
                        local_results.append(result)
                except Exception as e:
                    error_msg = f"Search failed for query '{query}': {str(e)}"
                    search_errors.append(error_msg)
                    log_and_handle_error(
                        e,
                        {
                            "query": query,
                            "search_type": str(validated_search_type),
                            "kb_name": self.kb.name,
                        },
                        level="warning",
                    )
            return local_results

        # Launch all queries concurrently
        tasks = [run_single(q) for q in queries]
        per_query_results = await asyncio.gather(*tasks, return_exceptions=True)

        for result in per_query_results:
            if isinstance(result, Exception):
                # Already logged inside run_single via log_and_handle_error
                continue
            all_results.extend(result)

        # If all searches failed, raise error
        if not all_results and search_errors:
            raise SearchError(
                message=f"All searches failed. Last error: {search_errors[-1]}",
                query=request.query,
                search_type=str(validated_search_type),
                kb_name=self.kb.name,
                details={"all_errors": search_errors},
            )

        return all_results

    async def _execute_single_search(
        self,
        query: str,
        query_embedding: list[float],
        search_type: "SearchType",
        top_k: int,
        request: SearchRequest,
    ) -> list[tuple[Document, float]]:
        """Execute a single search operation."""

        # Determine threshold based on search type
        threshold = (
            request.similarity_threshold if search_type.value != "keyword" else 0.0
        )

        # Get enhanced filters
        enhanced_filters = request.get_enhanced_filters()

        # Execute search
        # For vector DBs without native server-side filtering (FAISS), optional DuckDB prefilter using filters_sql
        filters_sql = request.additional_params.get("filters_sql")
        if (
            filters_sql
            and not hasattr(self.kb.vector_db, "collection")
            and not hasattr(self.kb.vector_db, "_pool")
        ):
            try:
                import duckdb  # Already in requirements

                # Build an in-memory table of documents (id, content, metadata)
                # For FAISS, we have doc_map
                candidates = None
                vdb = self.kb.vector_db
                if hasattr(vdb, "doc_map") and vdb.doc_map:
                    rows = [
                        (doc.id, doc.content, doc.metadata or {})
                        for doc in vdb.doc_map.values()
                    ]
                    con = duckdb.connect(database=":memory:")
                    con.execute(
                        "CREATE TABLE docs(id VARCHAR, content VARCHAR, metadata JSON);"
                    )
                    con.register("rows_view", rows)
                    con.execute("INSERT INTO docs SELECT * FROM rows_view;")
                    # Restrict filters_sql to SELECT id FROM docs WHERE ...
                    safe_sql = filters_sql.strip()
                    if not safe_sql.lower().startswith("select"):
                        safe_sql = f"SELECT id FROM docs WHERE {safe_sql}"
                    result = con.execute(safe_sql).fetchall()
                    candidates = set(r[0] for r in result)
                    con.close()
                if candidates:
                    # Run search and post-filter by candidate ids
                    results = await self.kb.vector_db.search(
                        query_embedding=query_embedding,
                        top_k=top_k,
                        threshold=threshold,
                        query=query,
                        search_type=search_type.value,
                        context_window=(
                            request.neighboring_chunks_count
                            if request.enable_surrounding_chunks
                            else 0
                        ),
                        metadata_filters=enhanced_filters,
                    )
                    return [
                        (doc, score)
                        for doc, score in results
                        if getattr(doc, "id", None) in candidates
                    ]
            except Exception as e:
                logger.warning(
                    f"DuckDB prefilter failed; falling back to standard path: {e}"
                )

        # Apply hybrid presets and multi-vector defaults when explicit params are absent
        add = dict(request.additional_params or {})
        if search_type.value == "hybrid":
            # Use fusion parameters from request, fallback to defaults
            if "alpha" not in add:
                add["alpha"] = request.fusion_alpha
            if "rrf_k" not in add:
                add["rrf_k"] = request.fusion_rrf_k
        # Multi-vector weights defaults from KB when not provided
        if (
            "title_alpha" not in add
            and getattr(self.kb, "default_title_alpha", None) is not None
        ):
            add["title_alpha"] = self.kb.default_title_alpha
        if "field_alphas" not in add and getattr(self.kb, "default_field_alphas", None):
            add["field_alphas"] = self.kb.default_field_alphas

        import asyncio as _asyncio
        return await _asyncio.wait_for(
            self.kb.vector_db.search(
                query_embedding=query_embedding,
                top_k=top_k,
                threshold=threshold,
                query=query,
                search_type=search_type.value,
                context_window=(
                    request.neighboring_chunks_count
                    if request.enable_surrounding_chunks
                    else 0
                ),
                metadata_filters=enhanced_filters,
                filters_sql=filters_sql,
                alpha=add.get("alpha"),
                rrf_k=add.get("rrf_k"),
                freshness_boost=add.get("freshness_boost"),
                freshness_half_life_days=add.get("freshness_half_life_days"),
                title_alpha=add.get("title_alpha"),
                query_title_embedding=add.get("query_title_embedding"),
                field_alphas=add.get("field_alphas"),
                query_field_embeddings=add.get("query_field_embeddings"),
            ),
            timeout=30.0,  # Increased from 8.0 to allow for slower operations
        )


class ResultProcessor:
    """Handles result processing: fusion, ranking, reranking, formatting."""

    def __init__(self, kb: "KnowledgeBase"):
        self.kb = kb

    async def process_results(
        self,
        search_results: list[SearchResult],
        request: SearchRequest,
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
        fused_results = await self._apply_result_fusion(search_results)

        # Step 2: Sort and limit results
        ranked_results = self._rank_and_limit_results(fused_results, request)

        # Step 3: Convert to Document format
        documents = self._convert_to_documents(ranked_results, request)

        # Step 4: Apply reranking if enabled or explicitly requested
        try:
            should_rerank = bool(self.kb.reranker)
            if request.additional_params and "rerank" in request.additional_params:
                should_rerank = bool(request.additional_params.get("rerank"))

            if should_rerank and documents:
                # Optionally create a reranker on the fly if requested and not present
                if self.kb.reranker is None and request.additional_params.get("rerank"):
                    try:
                        from framework.knowledge.rerankers.sentence_transformer import (
                            SentenceTransformerReranker,
                        )

                        model_name = (
                            request.additional_params.get("reranker_model")
                            or self.kb.reranker_model
                        )
                        self.kb._reranker = SentenceTransformerReranker(
                            model_name=model_name
                        )
                    except Exception as e:
                        logger.warning(
                            f"Failed to initialize reranker dynamically: {e}"
                        )
                # Apply reranking with timeout guard
                try:
                    # Properly await async reranking with asyncio timeout
                    import asyncio as _asyncio

                    from framework.utils.timeout_utils import get_timeout

                    documents = await _asyncio.wait_for(
                        self._apply_reranking(
                            documents, processed_query.processed_query
                        ),
                        timeout=get_timeout("knowledge_reranking"),
                    )
                except Exception:
                    logger.warning(
                        f"Reranking timed out after {get_timeout('knowledge_reranking')}s; proceeding without rerank"
                    )
        except Exception as e:
            logger.warning(f"Reranking step failed: {e}")

        # Step 5: Final trimming
        return documents[: request.top_k]

    async def _apply_result_fusion(
        self, results: list[SearchResult]
    ) -> list[SearchResult]:
        """Apply result fusion for multiple query results."""
        if len(set(r.source_query for r in results)) <= 1:
            # Single query, no fusion needed
            return results

        # Group by query and apply RRF
        query_groups = {}
        for result in results:
            if result.source_query not in query_groups:
                query_groups[result.source_query] = []
            query_groups[result.source_query].append((result.document, result.score))

        # Simple RRF fusion
        fused = self.kb._apply_reciprocal_rank_fusion(
            [
                (doc, score, query)
                for query, query_results in query_groups.items()
                for doc, score in query_results
            ]
        )

        # Convert back to SearchResult objects
        return [
            SearchResult(
                document=doc, score=score, source_query="fused", source_type="fused"
            )
            for doc, score in fused
        ]

    def _rank_and_limit_results(
        self, results: list[SearchResult], request: SearchRequest
    ) -> list[SearchResult]:
        """Sort results by score and apply initial limiting."""
        # Sort by score (descending)
        results.sort(key=lambda x: x.score, reverse=True)

        # Keep extra results for potential reranking
        expansion_factor = (
            3 if self.kb.reranker else 1
        )  # From YAML: reranking expansion
        limit = request.top_k * expansion_factor

        return results[:limit]

    def _convert_to_documents(
        self, results: list[SearchResult], request: SearchRequest
    ) -> list[Document]:
        """Convert SearchResult objects to final Document format."""
        documents = []

        for i, result in enumerate(results):
            doc = result.to_document(
                kb_name=self.kb.name,
                enable_surrounding_chunks=request.enable_surrounding_chunks,
            )
            documents.append(doc)

        return documents

    async def _apply_reranking(
        self, documents: list[Document], query: str
    ) -> list[Document]:
        """Apply reranking if reranker is available."""
        try:
            reranked = await self.kb.reranker.rerank(query, documents)
            limited = reranked[: self.kb.reranker_top_n]
            logger.debug(f"Reranked {len(documents)} documents to top {len(limited)}")
            return limited
        except Exception as e:
            logger.warning(f"Reranking failed: {e}")
            return documents


class SearchOrchestrator:
    """
    Orchestrates the complete search workflow using smaller, focused components.

    This replaces the massive 234-line search method with a clean, maintainable
    architecture that separates concerns and improves testability.
    """

    def __init__(self, kb: "KnowledgeBase"):
        self.kb = kb
        self.query_processor = QueryProcessor(kb)
        self.search_executor = SearchExecutor(kb)
        self.result_processor = ResultProcessor(kb)

    async def search(self, request: SearchRequest) -> SearchResponse:
        """
        Execute a complete search workflow.

        Args:
            request: Structured search request

        Returns:
            Complete search response with results and metadata

        Raises:
            SearchError: If search fails critically
        """
        start_time = time.time()

        try:
            # Ensure knowledge base is initialized
            await self._ensure_initialized()

            # Step 1: Process query
            processed_query, search_queries = await self.query_processor.process_query(
                request
            )

            # Step 2: Execute searches
            search_results = await self.search_executor.execute_searches(
                search_queries, request
            )

            # Step 3: Process results
            final_documents = await self.result_processor.process_results(
                search_results, request, processed_query
            )

            # Step 4: Create response
            search_time = (time.time() - start_time) * 1000  # Convert to milliseconds

            response = SearchResponse(
                results=final_documents,
                total_found=len(search_results),
                search_time_ms=search_time,
                query_processing=processed_query,
                processing_steps=processed_query.processing_steps,
            )

            # Add debug information
            response.add_debug_info("search_queries_count", len(search_queries))
            response.add_debug_info("raw_results_count", len(search_results))
            response.add_debug_info("kb_name", self.kb.name)

            logger.info(
                f"Search completed: {len(final_documents)} results in {search_time:.1f}ms"
            )
            return response

        except SearchError:
            # Re-raise search errors as-is
            raise
        except Exception as e:
            # Convert unexpected errors to SearchError
            search_time = (time.time() - start_time) * 1000
            raise SearchError(
                message=f"Unexpected search error: {str(e)}",
                query=request.query,
                search_type=str(request.search_type),
                kb_name=self.kb.name,
                details={"search_time_ms": search_time, "error_type": type(e).__name__},
            ) from e

    async def _ensure_initialized(self):
        """Ensure the knowledge base is properly initialized."""
        if not self.kb._initialized:
            try:
                await self.kb.initialize()
            except Exception as e:
                raise SearchError(
                    message=f"Failed to initialize knowledge base: {str(e)}",
                    kb_name=self.kb.name,
                    details={"initialization_error": str(e)},
                ) from e
