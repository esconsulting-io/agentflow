"""
Query expansion processor for adding synonyms and related terms.

This processor expands the user's query with semantically related terms,
synonyms, and alternative phrasings to improve recall in retrieval.
"""

import asyncio
import time
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from framework.llm.llm_protocol import LLMService

from framework.knowledge.query_processors.base import (
    BaseQueryProcessor,
    QueryProcessorConfig,
    QueryProcessorError,
    QueryProcessorResult,
)
from framework.logging.enhanced_logger import get_logger
from framework.services.service_registry import ServiceRegistry
from framework.utils.timeout_utils import get_timeout

logger = get_logger()


# Prompt for query expansion with synonyms and related terms
QUERY_EXPANSION_PROMPT = """\
Expand the following search query by adding synonyms, related terms, and alternative phrasings.
Return a single expanded query that incorporates these additions naturally.

Original query: {question}

Rules:
- Return ONE expanded query (not multiple lines)
- Include the original key terms
- Add 2-4 relevant synonyms or related terms
- Keep it natural and searchable
- Do NOT add explanations

Expanded query:"""


class QueryExpansionProcessor(BaseQueryProcessor):
    """
    Query expansion processor that adds synonyms and related terms.
    
    Unlike MultiQueryProcessor which generates multiple separate queries,
    this processor creates a single enriched query with additional terms
    to improve recall without multiplying search operations.
    
    Example:
        Input: "machine learning algorithms"
        Output: [
            "machine learning algorithms",  # Original
            "machine learning ML algorithms methods neural networks deep learning techniques"  # Expanded
        ]
    """

    DEFAULT_PROMPT_TEMPLATE = QUERY_EXPANSION_PROMPT

    def __init__(
        self,
        llm_service: Optional["LLMService"] = None,
        config: QueryProcessorConfig | None = None,
    ):
        """
        Initialize the query expansion processor.

        Args:
            llm_service: LLM service for generating expanded queries.
                         If None, will get from ServiceRegistry.
            config: Configuration for the processor
        """
        default_config = QueryProcessorConfig(
            enabled=True,
            parallel=True,  # Can run in parallel with other processors
            priority=45,  # Between HyDE (40) and multi-query (50)
            config={
                "include_original": True,
                "model": "gpt-4o-mini",
                "temperature": 0.3,  # Lower temp for focused expansion
                "max_tokens": 150,
                "prompt_template": QUERY_EXPANSION_PROMPT,
            },
        )

        # Merge with provided config
        if config:
            default_config.enabled = config.enabled
            default_config.parallel = config.parallel
            default_config.priority = config.priority
            default_config.config.update(config.config)

        super().__init__(default_config)

        # Initialize LLM service
        self.llm_service = llm_service
        if not self.llm_service:
            try:
                from framework.llm.llm_protocol import LLMService

                self.llm_service = ServiceRegistry.get("llm_service", LLMService)
            except Exception as e:
                logger.error(f"Failed to get LLM service from registry: {e}")
                raise QueryProcessorError(
                    "LLM service not available", self.processor_type, "initialization"
                ) from e

    async def process_query(self, query: str, **kwargs) -> QueryProcessorResult:
        """
        Expand the query with synonyms and related terms.

        Args:
            query: The original user query
            **kwargs: Additional arguments (can override config values)

        Returns:
            QueryProcessorResult with original and expanded queries
        """
        start_time = time.time()

        try:
            # Validate input
            if not query or not query.strip():
                raise QueryProcessorError("Query cannot be empty", self.processor_type, query)

            # Get configuration
            include_original = kwargs.get("include_original", self.get_config("include_original", True))
            from config.settings import DEFAULT_TOOL_LLM_MODEL
            model = kwargs.get("model", self.get_config("model", DEFAULT_TOOL_LLM_MODEL))
            temperature = kwargs.get("temperature", self.get_config("temperature", 0.3))
            max_tokens = kwargs.get("max_tokens", self.get_config("max_tokens", 150))
            prompt_template = kwargs.get(
                "prompt_template",
                self.get_config("prompt_template", self.DEFAULT_PROMPT_TEMPLATE),
            )

            logger.debug(f"Expanding query: '{query}'")

            # Prepare the prompt
            prompt = prompt_template.format(question=query)

            # Generate expanded query using LLM
            completion = await asyncio.wait_for(
                self.llm_service.create_chat_completion(
                    messages=[{"role": "user", "content": prompt}],
                    model=model,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    stream=False,
                ),
                timeout=get_timeout("knowledge_embedding"),
            )

            # Parse the response
            if not completion or not hasattr(completion, "choices") or not completion.choices:
                raise QueryProcessorError("LLM returned invalid response", self.processor_type, query)

            expanded_query = completion.choices[0].message.content.strip()

            # Build result queries
            result_queries = []
            if include_original:
                result_queries.append(query)
            
            # Only add expanded if it's different from original
            if expanded_query and expanded_query.lower() != query.lower():
                result_queries.append(expanded_query)

            processing_time = (time.time() - start_time) * 1000

            logger.debug(f"Expanded query to {len(expanded_query)} chars in {processing_time:.1f}ms")

            return QueryProcessorResult(
                queries=result_queries,
                original_query=query,
                processor_type=self.processor_type,
                processing_time_ms=processing_time,
                metadata={
                    "expanded_query_length": len(expanded_query),
                    "include_original": include_original,
                    "model": model,
                    "temperature": temperature,
                },
            )

        except Exception as e:
            processing_time = (time.time() - start_time) * 1000

            if isinstance(e, QueryProcessorError):
                raise

            logger.error(f"Query expansion failed: {str(e)}")
            raise QueryProcessorError(
                f"Failed to expand query: {str(e)}",
                self.processor_type,
                query,
            ) from e

    def __repr__(self) -> str:
        include_original = self.get_config("include_original", True)
        status = "enabled" if self.config.enabled else "disabled"
        return f"QueryExpansionProcessor({status}, include_original={include_original})"


__all__ = ["QueryExpansionProcessor"]
