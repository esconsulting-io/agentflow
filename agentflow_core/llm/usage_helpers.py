"""Shared helpers for provider usage and reviewed code-owned operation prices."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, TypedDict

from agentflow_core.llm import operation_catalog
from agentflow_core.llm.providers.reasoning import message_for_local_token_count


def count_local_tokens(
    *,
    model: str,
    messages: list[dict] | None = None,
    text: str | None = None,
    tools: list[dict] | None = None,
    tool_choice: Any = None,
    default_image_estimate: bool = False,
) -> int:
    """Estimate one local text or message payload, raising when measurement is unavailable."""
    import litellm  # noqa: PLC0415  # LAYER-1[optional-sdk]: load LiteLLM only for SDK requests or errors

    if (messages is None) == (text is None):
        raise ValueError("Token counting requires exactly one text or messages payload")
    counter = getattr(litellm, "token_counter", None)
    if not callable(counter):
        raise RuntimeError("Local token counter is unavailable")
    if messages is not None:
        messages = [message_for_local_token_count(message, model) for message in messages]
    options: dict[str, Any] = {"use_default_image_token_count": True} if default_image_estimate else {}
    if tool_choice is not None or default_image_estimate:
        options["tool_choice"] = tool_choice
    count = (
        counter(model=model, messages=messages, tools=tools, **options)
        if messages is not None
        else counter(model=model, text=text)
    )
    if type(count) is not int or count < 0 or (count == 0 and (text or messages or tools)):
        raise ValueError("Local token counter returned an invalid count")
    return count


class LiteLLMUnitPricing(TypedDict):
    basis: str
    rate: Decimal
    rate_key: str
    model_cost_key: str
    pricing_source: str
    cost_source: str
    pricing_version: str


def usage_field(usage: Any, key: str) -> Any:
    """Read a raw usage field across dict/object shapes."""
    return usage.get(key) if isinstance(usage, dict) else getattr(usage, key, None)


def usage_details(usage: Any, *keys: str) -> Any | None:
    """Read the first present nested usage detail object."""
    for key in keys:
        details = usage_field(usage, key)
        if details is None:
            continue
        if isinstance(details, dict) or hasattr(details, "__dict__") or hasattr(details, "model_dump"):
            return details
        raise ValueError(f"Usage detail field must be an object: {key}")
    return None


def _optional_count(usage: Any, *keys: str) -> int | None:
    """Read the first numeric usage field available across dict/object shapes."""
    for key in keys:
        value = usage_field(usage, key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ValueError(f"Usage field(s) must be non-negative integer counts: {key}")
        if isinstance(value, float) and not value.is_integer():
            raise ValueError(f"Usage field(s) must be non-negative integer counts: {key}")
        return int(value)
    return None


def usage_int(usage: Any, *keys: str) -> int:
    return _optional_count(usage, *keys) or 0


@dataclass(frozen=True)
class CacheTokenUsage:
    cache_read_tokens: int
    cache_creation_tokens: int
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0
    ttl_breakdown_present: bool = False


def extract_cache_tokens(usage: Any) -> CacheTokenUsage:
    """Extract aggregate cache usage plus exact Anthropic/Bedrock TTL writes.

    Providers expose cache hits and writes either on the usage object or in
    prompt/input token details. A missing aggregate allows the TTL split to
    supply it. An explicit zero must still agree with that split.

    Anthropic exposes ``cache_creation.ephemeral_5m_input_tokens`` and
    ``ephemeral_1h_input_tokens``. Bedrock Converse exposes the equivalent
    ``cacheDetails=[{ttl, inputTokens}]`` array. When either TTL breakdown is
    present, it must reconcile exactly to the aggregate write count.

    Missing fields return zero values; present malformed fields raise because
    cache counters feed billable token math.
    """
    if usage is None:
        return CacheTokenUsage(0, 0)

    cache_read = _optional_count(usage, "cache_read_input_tokens", "cacheReadInputTokens")
    cache_create = _optional_count(usage, "cache_creation_input_tokens", "cacheWriteInputTokens")
    details = usage_details(usage, "prompt_tokens_details", "input_tokens_details")
    if details is not None:
        if cache_read is None:
            cache_read = _optional_count(details, "cached_tokens")
        if cache_create is None:
            cache_create = _optional_count(details, "cache_creation_tokens", "cache_write_tokens")

    ttl_breakdown: tuple[int, int] | None = None

    def accept_ttl_breakdown(five_minutes: int, one_hour: int) -> None:
        nonlocal ttl_breakdown
        candidate = (five_minutes, one_hour)
        if ttl_breakdown is not None and ttl_breakdown != candidate:
            raise ValueError("Provider cache-write TTL breakdowns disagree")
        ttl_breakdown = candidate

    for container in (usage, details):
        if container is None:
            continue
        cache_creation = usage_field(container, "cache_creation")
        if cache_creation is None:
            cache_creation = usage_field(container, "cache_creation_token_details")
        if cache_creation is not None:
            if not (
                isinstance(cache_creation, dict)
                or hasattr(cache_creation, "__dict__")
                or hasattr(cache_creation, "model_dump")
            ):
                raise ValueError("cache_creation must be an object")
            accept_ttl_breakdown(
                usage_int(cache_creation, "ephemeral_5m_input_tokens"),
                usage_int(cache_creation, "ephemeral_1h_input_tokens"),
            )
        cache_details = usage_field(container, "cache_details")
        if cache_details is None:
            cache_details = usage_field(container, "cacheDetails")
        if cache_details is not None:
            if not isinstance(cache_details, (list, tuple)):
                raise ValueError("cacheDetails must be a list")
            by_ttl = {"5m": 0, "1h": 0}
            for detail in cache_details:
                ttl = usage_field(detail, "ttl")
                tokens = usage_int(detail, "input_tokens", "inputTokens")
                if ttl not in by_ttl:
                    if tokens:
                        raise ValueError(f"Unsupported cacheDetails ttl {ttl!r}")
                    continue
                by_ttl[ttl] += tokens
            accept_ttl_breakdown(by_ttl["5m"], by_ttl["1h"])

    cache_read_tokens = cache_read or 0
    if ttl_breakdown is None:
        return CacheTokenUsage(cache_read_tokens, cache_create or 0)
    five_minutes, one_hour = ttl_breakdown
    detailed_total = five_minutes + one_hour
    if cache_create is not None and cache_create != detailed_total:
        raise ValueError("Cache-write TTL breakdown does not equal cache_creation_input_tokens")
    return CacheTokenUsage(
        cache_read_tokens,
        detailed_total,
        cache_write_5m_tokens=five_minutes,
        cache_write_1h_tokens=one_hour,
        ttl_breakdown_present=True,
    )


def extract_reasoning_tokens(usage: Any) -> int:
    """Read reasoning counts, including native Anthropic output thinking tokens."""
    if usage is None:
        return 0

    if usage_field(usage, "reasoning_tokens") is not None:
        return usage_int(usage, "reasoning_tokens")
    for details_name in ("completion_tokens_details", "output_tokens_details"):
        details = usage_details(usage, details_name)
        if details is None:
            continue
        reasoning_tokens = _optional_count(details, "reasoning_tokens", "thinking_tokens")
        if reasoning_tokens is not None:
            return reasoning_tokens
    return 0


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    cache_write_5m_tokens: int
    cache_write_1h_tokens: int
    cache_write_ttl_breakdown_present: bool
    reasoning_tokens: int
    provider_reported: bool = False

    @classmethod
    def from_provider(cls, usage: Any, *, responses: bool = False) -> TokenUsage:
        cache = extract_cache_tokens(usage)
        return cls(
            input_tokens=usage_int(usage, "input_tokens", "prompt_tokens")
            if responses
            else usage_int(usage, "prompt_tokens", "input_tokens"),
            output_tokens=usage_int(usage, "output_tokens", "completion_tokens")
            if responses
            else usage_int(usage, "completion_tokens", "output_tokens"),
            cache_read_tokens=cache.cache_read_tokens,
            cache_creation_tokens=cache.cache_creation_tokens,
            cache_write_5m_tokens=cache.cache_write_5m_tokens,
            cache_write_1h_tokens=cache.cache_write_1h_tokens,
            cache_write_ttl_breakdown_present=cache.ttl_breakdown_present,
            reasoning_tokens=extract_reasoning_tokens(usage),
            provider_reported=usage is not None,
        )


def _operation_input_pricing(model: str, operation: str) -> LiteLLMUnitPricing | None:

    price = operation_catalog.OPERATION_PRICES.get(model)
    if price is None or price.operation != operation:
        return None
    return {
        "basis": "token" if price.unit == "token" else "query",
        "rate": price.unit_price / price.unit_size,
        "rate_key": price.meter,
        "model_cost_key": model,
        "pricing_source": "code_model_catalog",
        "cost_source": "code_model_catalog",
        "pricing_version": operation_catalog.OPERATION_CATALOG_DIGEST,
    }


def embedding_input_pricing(model: str) -> LiteLLMUnitPricing | None:
    """Return only reviewed JSON embedding prices, never LiteLLM fallback rates."""
    return _operation_input_pricing(model, "embedding")


def embedding_input_cost_per_token(model: str) -> Decimal | None:
    pricing = embedding_input_pricing(model)
    return pricing["rate"] if pricing else None


def rerank_input_pricing(model: str) -> LiteLLMUnitPricing | None:
    """Uncatalogued rerank models are unavailable until reviewed prices are added."""
    return _operation_input_pricing(model, "rerank")
