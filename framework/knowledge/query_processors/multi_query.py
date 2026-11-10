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

MULTI_QUERY_MAX_TOKENS = 400


# JSON-schema response format for the multi-query LLM call. The model is
# forced to return {"queries": ["...", "..."]} — no line splitting, no list
# markers, no numbering regex on our side. Paired with MULTI_QUERY_EXPANSION_PROMPT.
_MULTI_QUERY_RESPONSE_FORMAT = strict_json_schema(
    "multi_query_expansion",
    properties={
        "queries": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Alternative phrasings of the original question.",
        },
    },
    required=["queries"],
)


class MultiQueryProcessor(BaseQueryProcessor):
    """
    Generate multiple query variants for improved retrieval recall.

    Follows LangChain's MultiQueryRetriever pattern: one LLM call produces
    N alternative phrasings of the original query. Each variant is searched
    independently and the results are fused downstream.

    The LLM is constrained via a strict JSON schema response format, so
    the response is always a well-typed list of strings — no regex, no
    newline parsing, no list-marker stripping.

    Example:
        Input: "What is machine learning?"
        Output: [
            "What is machine learning?",
            "How does machine learning work?",
            "Explain machine learning concepts",
            "Define artificial intelligence and ML",
            "What are machine learning algorithms?"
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
            priority=50,
            config={
                "num_queries": 5,
                "include_original": True,
                "max_tokens": MULTI_QUERY_MAX_TOKENS,
            },
        )
        if config:
            default_config.enabled = config.enabled
            default_config.parallel = config.parallel
            default_config.priority = config.priority
            default_config.config.update(config.config)
        super().__init__(default_config, llm_service)

    async def process_query(self, query: str, **kwargs) -> QueryProcessorResult:
        """Generate multiple query variants via an LLM call with JSON-schema output."""
        start_time = time.monotonic()
        if not query or not query.strip():
            raise QueryProcessorError("Query cannot be empty", self.processor_type, query)

        num_queries = kwargs.get("num_queries", self.get_config("num_queries", 5))
        include_original = kwargs.get("include_original", self.get_config("include_original", True))
        model = kwargs.get("model", self.get_config("model"))
        temperature = kwargs.get("temperature", self.get_config("temperature"))
        max_tokens = kwargs.get("max_tokens", self.get_config("max_tokens", MULTI_QUERY_MAX_TOKENS))

        # Prompt loaded lazily to avoid a circular import at module load.
        from framework.prompts.kb_prompts import MULTI_QUERY_EXPANSION_PROMPT

        prompt = MULTI_QUERY_EXPANSION_PROMPT.format(num_queries=num_queries, question=query)

        from framework.services.tenant_llm_service import resolve_tenant_model

        try:
            resolved = await resolve_tenant_model(
                get_tenant_id(), model, task="multi-query expansion", require_json_schema=True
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
                    response_format=_MULTI_QUERY_RESPONSE_FORMAT,
                    tenant_id=get_tenant_id(),
                ),
                timeout=float(get_performance_constant("query_processing_llm_timeout", 8.0)),
            )
        except Exception as e:  # noqa: BLE001 — degrade gracefully
            raise QueryProcessorError(f"Failed to generate query variants: {e}", self.processor_type, query) from e

        generated = _parse_queries(completion, query, self.processor_type)
        generated = [q for q in generated if q and q != query][:num_queries]

        # Dedupe case-insensitively while preserving order; optionally prepend the original.
        seen: set[str] = set()
        unique_queries: list[str] = []
        candidates = ([query] if include_original else []) + generated
        for q in candidates:
            key = q.lower()
            if key not in seen:
                seen.add(key)
                unique_queries.append(q)

        processing_time = (time.monotonic() - start_time) * 1000
        logger.debug(f"Generated {len(unique_queries)} unique query variants in {processing_time:.1f}ms")

        return QueryProcessorResult(
            queries=unique_queries,
            original_query=query,
            processor_type=self.processor_type,
            processing_time_ms=processing_time,
            metadata={
                "num_requested": num_queries,
                "num_generated": len(generated),
                "num_unique": len(unique_queries),
                "include_original": include_original,
                "model": model,
                "temperature": temperature,
            },
        )

    def validate_config(self) -> bool:
        num_queries = self.get_config("num_queries", 5)
        if not isinstance(num_queries, int) or not 1 <= num_queries <= 10:
            logger.warning(f"Invalid num_queries: {num_queries}. Should be 1-10.")
            return False
        temperature = self.get_config("temperature")
        if temperature is not None and (not isinstance(temperature, (int, float)) or not 0 <= temperature <= 1):
            logger.warning(f"Invalid temperature: {temperature}. Should be 0-1.")
            return False
        return True

    def __repr__(self) -> str:
        num_queries = self.get_config("num_queries", 5)
        include_original = self.get_config("include_original", True)
        status = "enabled" if self.config.enabled else "disabled"
        return f"MultiQueryProcessor({status}, queries={num_queries}, include_original={include_original})"


def _parse_queries(completion: Any, query: str, processor_type: str) -> list[str]:
    """Extract the `queries` list from a structured-output completion.

    The response_format schema constrains the LLM to emit
    `{"queries": [...]}`, but providers can still return unparseable JSON
    on hard failures; surface that as a QueryProcessorError rather than a
    silent empty list.
    """
    if not completion or not getattr(completion, "choices", None):
        raise QueryProcessorError("LLM returned empty response", processor_type, query)
    content = (completion.choices[0].message.content or "").strip()
    try:
        payload = json.loads(content)
    except json.JSONDecodeError as e:
        raise QueryProcessorError(f"LLM returned non-JSON despite schema constraint: {e}", processor_type, query) from e
    queries = payload.get("queries") if isinstance(payload, dict) else None
    if not isinstance(queries, list):
        raise QueryProcessorError("LLM response missing `queries` array", processor_type, query)
    return [q.strip() for q in queries if isinstance(q, str) and q.strip()]
