"""
HyDE (Hypothetical Document Embeddings) processor.

Based on Gao et al. 2022, "Precise Zero-Shot Dense Retrieval without
Relevance Labels". Generates a hypothetical answer passage to the query
and uses it as an additional search target — real answer passages are
typically closer in embedding space to real documents than questions are.
"""

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from framework.llm.litellm_service import LiteLLMService

from framework.context.tool_context import get_tenant_id
from framework.knowledge.query_processors.base import (
    BaseQueryProcessor,
    QueryProcessorConfig,
    QueryProcessorError,
    QueryProcessorResult,
)
from framework.knowledge.search_config import get_performance_constant
from framework.llm.model_registry import background_reasoning_for_model
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

HYDE_MAX_TOKENS = 400


# JSON-schema response format for HyDE. The LLM is constrained to emit
# `{"passage": "..."}` so we never have to strip chatty prefixes like
# "Here's a hypothetical passage:" or clean markdown wrappers.
_HYDE_RESPONSE_FORMAT = strict_json_schema(
    "hyde_passage",
    properties={
        "passage": {
            "type": "string",
            "description": (
                "A plausible answer passage to the user's question, written "
                "as if extracted from a real document. Detailed and "
                "informative; no preamble, no meta commentary."
            ),
        },
    },
    required=["passage"],
)


class HyDEProcessor(BaseQueryProcessor):
    """Generate a hypothetical answer passage and search on its embedding.

    Output queries list contains the original query (if
    `include_original=True`) followed by the hypothetical passage. Both
    get embedded and searched; results are fused downstream.

    Example:
        Input: "What causes climate change?"
        Output: [
            "What causes climate change?",
            "Climate change is primarily caused by human activities, particularly...",
        ]
    """

    def __init__(
        self,
        llm_service: Optional["LiteLLMService"] = None,
        config: QueryProcessorConfig | None = None,
    ):
        default_config = QueryProcessorConfig(
            enabled=True,
            parallel=True,
            priority=40,  # higher priority than multi-query — runs earlier
            config={
                "include_original": True,
                "max_tokens": HYDE_MAX_TOKENS,
            },
        )
        if config:
            default_config.enabled = config.enabled
            default_config.parallel = config.parallel
            default_config.priority = config.priority
            default_config.config.update(config.config)
        super().__init__(default_config, llm_service)

    async def process_query(self, query: str, **kwargs) -> QueryProcessorResult:
        """Generate a hypothetical passage via an LLM call with JSON-schema output."""
        start_time = time.monotonic()
        if not query or not query.strip():
            raise QueryProcessorError("Query cannot be empty", self.processor_type, query)

        include_original = kwargs.get("include_original", self.get_config("include_original", True))
        model = kwargs.get("model", self.get_config("model"))
        temperature = kwargs.get("temperature", self.get_config("temperature"))
        max_tokens = kwargs.get("max_tokens", self.get_config("max_tokens", HYDE_MAX_TOKENS))

        # Lazy prompt import — kb_prompts imports this module indirectly via registry.
        from framework.prompts.kb_prompts import HYDE_PROMPT

        prompt = HYDE_PROMPT.format(question=query)

        from framework.services.tenant_llm_service import resolve_tenant_model

        try:
            resolved = await resolve_tenant_model(
                get_tenant_id(), model, task="HyDE passage generation", require_json_schema=True
            )
            model = resolved.model
            completion = await asyncio.wait_for(
                self._get_llm_service().create_chat_completion(
                    messages=[{"role": "user", "content": prompt}],
                    model=model,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    stream=False,
                    # Pin background reasoning explicitly: this helper must never inherit a
                    # chat-path reasoning default, whose change would silently move its
                    # cost and latency budget.
                    reasoning=background_reasoning_for_model(model),
                    _resolved_model=resolved,
                    response_format=_HYDE_RESPONSE_FORMAT,
                    tenant_id=get_tenant_id(),
                ),
                timeout=float(get_performance_constant("query_processing_llm_timeout", 8.0)),
            )
        except Exception as e:  # noqa: BLE001 — degrade gracefully
            raise QueryProcessorError(f"Failed to generate HyDE passage: {e}", self.processor_type, query) from e

        passage = _parse_passage(completion, query, self.processor_type)

        result_queries: list[str] = []
        if include_original:
            result_queries.append(query)
        if passage:
            result_queries.append(passage)

        processing_time = (time.monotonic() - start_time) * 1000
        logger.debug(f"Generated HyDE passage ({len(passage)} chars) in {processing_time:.1f}ms")

        return QueryProcessorResult(
            queries=result_queries,
            original_query=query,
            processor_type=self.processor_type,
            processing_time_ms=processing_time,
            metadata={
                "hyde_passage_length": len(passage),
                "include_original": include_original,
                "model": model,
                "temperature": temperature,
            },
        )

    def __repr__(self) -> str:
        include_original = self.get_config("include_original", True)
        status = "enabled" if self.config.enabled else "disabled"
        return f"HyDEProcessor({status}, include_original={include_original})"


def _parse_passage(completion: Any, query: str, processor_type: str) -> str:
    """Extract `passage` from a structured-output completion."""
    if not completion or not getattr(completion, "choices", None):
        raise QueryProcessorError("LLM returned empty response", processor_type, query)
    content = (completion.choices[0].message.content or "").strip()
    try:
        payload = json.loads(content)
    except json.JSONDecodeError as e:
        raise QueryProcessorError(f"LLM returned non-JSON despite schema constraint: {e}", processor_type, query) from e
    passage = payload.get("passage") if isinstance(payload, dict) else None
    if not isinstance(passage, str):
        raise QueryProcessorError("LLM response missing `passage` string", processor_type, query)
    return passage.strip()


__all__ = ["HyDEProcessor"]
