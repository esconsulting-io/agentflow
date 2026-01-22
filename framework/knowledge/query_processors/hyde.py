"""
HyDE (Hypothetical Document Embeddings) processor for improved semantic search.

Based on the paper "Precise Zero-Shot Dense Retrieval without Relevance Labels"
by Gao et al. (2022). This technique generates a hypothetical answer to the query,
then uses that answer's embedding for retrieval, which often matches relevant
documents better than the query embedding alone.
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

# Lazy import to avoid circular dependency
_HYDE_PROMPT = None


def _get_hyde_prompt() -> str:
    """Get HYDE prompt with lazy loading to avoid circular imports."""
    global _HYDE_PROMPT
    if _HYDE_PROMPT is None:
        from framework.prompts.kb_prompts import HYDE_PROMPT
        _HYDE_PROMPT = HYDE_PROMPT
    return _HYDE_PROMPT


class HyDEProcessor(BaseQueryProcessor):
    """
    HyDE (Hypothetical Document Embeddings) processor.
    
    Generates a hypothetical document passage that would answer the query,
    then uses both the original query and the hypothetical passage for search.
    This improves semantic matching by bridging the query-document vocabulary gap.
    
    Example:
        Input: "What causes climate change?"
        Output: [
            "What causes climate change?",  # Original
            "Climate change is primarily caused by human activities, particularly..."  # HyDE
        ]
    """

    def __init__(
        self,
        llm_service: Optional["LLMService"] = None,
        config: QueryProcessorConfig | None = None,
    ):
        """
        Initialize the HyDE processor.

        Args:
            llm_service: LLM service for generating hypothetical documents. 
                         If None, will get from ServiceRegistry.
            config: Configuration for the processor
        """
        default_config = QueryProcessorConfig(
            enabled=True,
            parallel=True,  # Can run in parallel with other processors
            priority=40,  # Higher priority than multi-query (runs earlier)
            config={
                "include_original": True,
                "model": "gpt-4o-mini",
                "temperature": 0.7,  # Higher temp for creative generation
                "max_tokens": 300,
                "prompt_template": None,  # Will use DEFAULT_PROMPT_TEMPLATE at runtime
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
        Generate a hypothetical document passage for the query.

        Args:
            query: The original user query
            **kwargs: Additional arguments (can override config values)

        Returns:
            QueryProcessorResult with original query and hypothetical passage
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
            temperature = kwargs.get("temperature", self.get_config("temperature", 0.7))
            max_tokens = kwargs.get("max_tokens", self.get_config("max_tokens", 300))
            config_template = self.get_config("prompt_template", None)
            if config_template is None:
                config_template = _get_hyde_prompt()
            prompt_template = kwargs.get("prompt_template", config_template)

            logger.debug(f"Generating HyDE passage for: '{query}'")

            # Prepare the prompt
            prompt = prompt_template.format(question=query)

            # Generate hypothetical document using LLM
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

            hyde_passage = completion.choices[0].message.content.strip()

            # Build result queries
            result_queries = []
            if include_original:
                result_queries.append(query)
            
            if hyde_passage:
                result_queries.append(hyde_passage)

            processing_time = (time.time() - start_time) * 1000

            logger.debug(f"Generated HyDE passage ({len(hyde_passage)} chars) in {processing_time:.1f}ms")

            return QueryProcessorResult(
                queries=result_queries,
                original_query=query,
                processor_type=self.processor_type,
                processing_time_ms=processing_time,
                metadata={
                    "hyde_passage_length": len(hyde_passage),
                    "include_original": include_original,
                    "model": model,
                    "temperature": temperature,
                },
            )

        except Exception as e:
            processing_time = (time.time() - start_time) * 1000

            if isinstance(e, QueryProcessorError):
                raise

            logger.error(f"HyDE processing failed: {str(e)}")
            raise QueryProcessorError(
                f"Failed to generate HyDE passage: {str(e)}",
                self.processor_type,
                query,
            ) from e

    def __repr__(self) -> str:
        include_original = self.get_config("include_original", True)
        status = "enabled" if self.config.enabled else "disabled"
        return f"HyDEProcessor({status}, include_original={include_original})"


__all__ = ["HyDEProcessor"]
