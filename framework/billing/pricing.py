"""LLM cost computation against the canonical model registry.

Rates live in :mod:`framework.llm.model_registry` as ``ModelSpec.cost_per_1k_tokens``
— the same source that feeds the ``/api/v1/models`` UI endpoint. This module
only computes per-call cost; it does not maintain a second rate table.

Update ``PRICING_VERSION`` any time a rate in ``model_registry`` changes so
rows in ``llm_usage_events`` remain auditable against a known rate snapshot.

The lookup in :func:`compute_cost` raises ``KeyError`` on unknown models by
design — silently defaulting to zero would under-bill customers and hide
misconfiguration. Callers should either add the model to ``model_registry``
or explicitly handle the exception.

Cached-rate convention (documented on ``ModelSpec.cost_per_1k_tokens``):
- Anthropic: ``cached`` (read) == input / 10; ``cache_write`` == input * 1.25.
- OpenAI:    ``cached`` == input / 10; cache creation is auto, priced at input.
- xAI:       ``cached`` == input / 4; cache creation is auto, priced at input.
- Google:    Gemini context-cache read pricing varies by model/tier; creation
             is treated as input for the per-call compute path.
"""

from typing import TypedDict

from framework.llm.model_registry import get_model_spec, get_supported_model_ids

PRICING_VERSION = "2026-05-28"


def has_model_pricing(model_name: str) -> bool:
    spec = get_model_spec(model_name)
    return spec is not None and spec.cost_per_1k_tokens is not None


def _canonical_model_id(model_name: str) -> str:
    """Return the provider-qualified registry id for bare aliases."""
    if "/" in model_name:
        return model_name

    spec = get_model_spec(model_name)
    if spec is None:
        return model_name
    for candidate in get_supported_model_ids():
        if get_model_spec(candidate) is spec:
            return candidate
    return model_name


class CostBreakdown(TypedDict):
    """Typed return for :func:`compute_cost` so callers don't have to cast.

    All cost fields are ``float`` USD. ``pricing_version`` stamps which
    rate snapshot produced the numbers.
    """

    input_cost_usd: float
    output_cost_usd: float
    cached_cost_usd: float
    cache_write_cost_usd: float
    total_cost_usd: float
    pricing_version: str
    pricing_basis: dict[str, object]


def compute_cost(
    *,
    model_name: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int = 0,
    cache_write_tokens: int = 0,
    service_tier: str | None = None,
) -> CostBreakdown:
    """Return per-call cost breakdown in USD.

    Args:
        model_name: Model identifier accepted by
            :func:`framework.llm.model_registry.get_model_spec` — either
            provider-qualified (``"anthropic/claude-opus-4-6"``) or a bare
            alias (``"claude-opus-4-6"``).
        input_tokens: Non-cached input tokens.
        output_tokens: Generated output tokens (reasoning billed as output).
        cached_tokens: Cached-read input tokens (discounted rate).
        cache_write_tokens: Cache-creation input tokens (Anthropic bills at
            1.25x input; other providers typically report 0 here).

    Returns:
        :class:`CostBreakdown` with typed ``float`` cost fields plus
        ``pricing_version``.

    Raises:
        KeyError: If the model has no spec or no ``cost_per_1k_tokens`` set
            in the registry. Fail loud — do not silently charge zero.
    """
    spec = get_model_spec(model_name)
    if spec is None or spec.cost_per_1k_tokens is None:
        raise KeyError(f"No pricing for model: {model_name!r}")
    rates = spec.cost_per_1k_tokens
    billable_input_tokens = input_tokens + cached_tokens + cache_write_tokens
    rate_tier = "standard"
    if (
        spec.long_context_token_threshold is not None
        and spec.long_context_cost_per_1k_tokens is not None
        and billable_input_tokens > spec.long_context_token_threshold
    ):
        rates = spec.long_context_cost_per_1k_tokens
        rate_tier = "long_context"

    input_cost = (input_tokens / 1000) * rates["input"]
    output_cost = (output_tokens / 1000) * rates["output"]
    cached_cost = (cached_tokens / 1000) * rates["cached"]
    cache_write_cost = (cache_write_tokens / 1000) * rates["cache_write"]
    total_cost = input_cost + output_cost + cached_cost + cache_write_cost

    canonical_model_name = _canonical_model_id(model_name)

    return {
        "input_cost_usd": input_cost,
        "output_cost_usd": output_cost,
        "cached_cost_usd": cached_cost,
        "cache_write_cost_usd": cache_write_cost,
        "total_cost_usd": total_cost,
        "pricing_version": PRICING_VERSION,
        "pricing_basis": {
            "model_name": canonical_model_name,
            "provider": spec.provider,
            "rate_tier": rate_tier,
            "service_tier": service_tier or "default",
            "billable_input_tokens": billable_input_tokens,
            "long_context_token_threshold": spec.long_context_token_threshold,
            "pricing_version": PRICING_VERSION,
        },
    }
