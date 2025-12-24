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
from framework.knowledge.exceptions import SearchError
from framework.knowledge.search_models import (
    ProcessedQuery,
    SearchRequest,
    SearchResponse,
    SearchResult,
)
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class QueryProcessor:
    """Handles query processing: rewriting, expansion, HyDE, etc."""

    def __init__(self, kb: "KnowledgeBase"):
        self.kb = kb

    async def process_query(self, request: SearchRequest) -> tuple[ProcessedQuery, list[str]]:
        """
        Process the query through various enhancement steps.

        Args:
            request: Search request with query and processing options

        Returns:
            A tuple of (ProcessedQuery, List[str]) where the list contains the final query/queries to execute

        Raises:
            SearchError: If query processing fails critically
        """
        processed = ProcessedQuery(original_query=request.query, processed_query=request.query)

        if await self._should_use_query_rewrite(request):
            processed.processed_query = await self._apply_query_rewrite(processed.processed_query, processed)

        if request.enable_query_expansion:
            processed.processed_query = await self._apply_query_expansion(processed.processed_query, processed)

        if request.enable_hyde:
            processed.processed_query = await self._apply_hyde(request.query, processed.processed_query, processed)

        queries = await self._apply_modular_processing(processed.processed_query, request, processed)

        return processed, queries

    async def _should_use_query_rewrite(self, request: SearchRequest) -> bool:
        """Determine if query rewriting should be used."""
        if request.enable_query_rewrite:
            return bool(self.kb.query_rewriter)
        return False

    async def _apply_query_rewrite(self, query: str, processed: ProcessedQuery) -> str:
        """Apply query rewriting if available."""
        if not self.kb.query_rewriter:
            return query

        rewritten = await self.kb.query_rewriter.rewrite(query, None)
        processed.add_processing_step("query_rewrite", {"original": query, "rewritten": rewritten})
        return rewritten

    async def _apply_query_expansion(self, query: str, processed: ProcessedQuery) -> str:
        """Apply query expansion using LLM."""
        expanded = await self.kb._expand_query(query)
        processed.add_processing_step("query_expansion", {"original": query, "expanded": expanded})
        return expanded

    async def _apply_hyde(self, original: str, current: str, processed: ProcessedQuery) -> str:
        """Apply HyDE (Hypothetical Document Embeddings) processing."""
        hyde_query = await self.kb._apply_hyde(original, current)
        processed.add_processing_step("hyde", {"original": original, "current": current, "hyde": hyde_query})
        return hyde_query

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
            return queries
        else:
            return [query]


class SearchExecutor:
    """Handles the actual search execution across vector databases."""

    def __init__(self, kb: "KnowledgeBase"):
        self.kb = kb

    async def execute_searches(self, queries: list[str], request: SearchRequest) -> list[SearchResult]:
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
                query_embedding = await self.kb.embedder.embed_query(query)

                query_results = await self._execute_single_search(
                    query,
                    query_embedding,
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

        tasks = [run_single(q) for q in queries]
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
        threshold = request.similarity_threshold if search_type.value != "keyword" else 0.0
        enhanced_filters = request.get_enhanced_filters()
        filters_sql = request.additional_params.get("filters_sql")
        add = request.additional_params
        
        title_alpha = add.get("title_alpha") or self.kb.default_title_alpha
        field_alphas = add.get("field_alphas") or self.kb.default_field_alphas

        # API verified: PGVectorDB.search() via asyncpg
        return await asyncio.wait_for(
            self.kb.vector_db.search(
                query_embedding=query_embedding,
                top_k=top_k,
                threshold=threshold,
                query=query,
                search_type=search_type.value,
                context_window=(request.neighboring_chunks_count if request.enable_surrounding_chunks else 0),
                metadata_filters=enhanced_filters,
                filters_sql=filters_sql,
                alpha=request.alpha,
                rrf_k=request.rrf_k,
                freshness_boost=add.get("freshness_boost"),
                freshness_half_life_days=add.get("freshness_half_life_days"),
                title_alpha=title_alpha,
                query_title_embedding=add.get("query_title_embedding"),
                field_alphas=field_alphas,
                query_field_embeddings=add.get("query_field_embeddings"),
            ),
            timeout=30.0,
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

        # Step 3: Convert to Document format (baseline)
        documents = self._convert_to_documents(ranked_results, request)

        # Context expansion handled in retrieval tool after MMR
        # (This simplifies orchestrator and avoids metadata complexity)

        if self.kb.reranker and documents:
            from framework.utils.timeout_utils import get_timeout

            documents = await asyncio.wait_for(
                self._apply_reranking(documents, processed_query.processed_query),
                timeout=get_timeout("knowledge_reranking"),
            )

        return documents[: request.top_k]

    async def _apply_result_fusion(self, results: list[SearchResult]) -> list[SearchResult]:
        """Apply result fusion for multiple query results."""
        if len({r.source_query for r in results}) <= 1:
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
            [(doc, score, query) for query, query_results in query_groups.items() for doc, score in query_results]
        )

        # Convert back to SearchResult objects
        return [
            SearchResult(document=doc, score=score, source_query="fused", source_type="fused") for doc, score in fused
        ]

    def _rank_and_limit_results(self, results: list[SearchResult], request: SearchRequest) -> list[SearchResult]:
        """Sort results by score and apply initial limiting."""
        # Deterministic sort: score desc, document id asc
        def _doc_id(result: SearchResult) -> str:
            try:
                return str(getattr(result.document, "id", ""))
            except Exception:
                return ""

        results.sort(key=lambda r: (-float(r.score or 0.0), _doc_id(r)))

        # Keep extra results for potential reranking (3x if reranker configured)
        expansion_factor = 3 if self.kb.reranker else 1
        limit = request.top_k * expansion_factor
        return results[:limit]

    def _convert_to_documents(self, results: list[SearchResult], request: SearchRequest) -> list[Document]:
        """Convert SearchResult objects to final Document format."""
        documents = []

        for _i, result in enumerate(results):
            doc = result.to_document(
                kb_name=self.kb.name,
                enable_surrounding_chunks=request.enable_surrounding_chunks,
            )
            documents.append(doc)

        return documents

    async def _apply_reranking(self, documents: list[Document], query: str) -> list[Document]:
        """Apply reranking if reranker is available."""
        reranked = await self.kb.reranker.rerank(query, documents)
        return reranked[: self.kb.reranker_top_n]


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

        await self._ensure_initialized()

        processed_query, search_queries = await self.query_processor.process_query(request)

        search_results = await self.search_executor.execute_searches(search_queries, request)

        final_documents = await self.result_processor.process_results(search_results, request, processed_query)

        search_time = (time.time() - start_time) * 1000

        response = SearchResponse(
            results=final_documents,
            total_found=len(search_results),
            search_time_ms=search_time,
            query_processing=processed_query,
            processing_steps=processed_query.processing_steps,
        )

        response.add_debug_info("search_queries_count", len(search_queries))
        response.add_debug_info("raw_results_count", len(search_results))
        response.add_debug_info("kb_name", self.kb.name)

        return response

    async def _ensure_initialized(self):
        """Ensure the knowledge base is properly initialized."""
        if not self.kb._initialized:
            await self.kb.initialize()
