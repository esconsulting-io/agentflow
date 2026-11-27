"""Query processing before a knowledge-base search: conversation-aware rewrite, HyDE and multi-query."""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.search_models import ProcessedQuery, SearchParams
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

    Search execution, fusion and reranking happen in
    ``framework.knowledge.multi_kb_search.search_knowledge_bases``.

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
            # happened in `processing_metadata` and (for multi-KB) `advanced_features.query_rewrite_skipped`.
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
        from framework.knowledge.query_processors.base import QueryProcessorConfig
        from framework.knowledge.query_processors.hyde import HyDEProcessor
        from framework.knowledge.query_processors.multi_query import MultiQueryProcessor
        from framework.knowledge.query_processors.pipeline import QueryPipeline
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
