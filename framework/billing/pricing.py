"""LLM cost computation against the canonical model registry.

Rates live in :mod:`framework.llm.model_registry` as ``ModelSpec.cost_per_1k_tokens``
— the same source that feeds the ``/api/v1/models`` UI endpoint. This module
only computes per-call cost; it does not maintain a second rate table.

When the model-catalog overlay (:mod:`framework.llm.model_catalog`) is active,
``get_model_spec`` serves catalog-refreshed rates. :func:`compute_cost` derives
each row's ``pricing_version`` per model from the rates that priced it: the
active catalog snapshot id for a model the overlay overrode, else the code
``PRICING_VERSION`` for a code-priced model — so a code-priced row never claims
a snapshot repricing it never received. ``PRICING_VERSION`` is the code rate
snapshot id; update it any time a code rate in ``model_registry`` changes so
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

from framework.llm.model_registry import (
    get_active_catalog_snapshot_id,
    get_canonical_model_id,
    get_code_model_spec,
    get_model_spec,
)

PRICING_VERSION = "2026-05-28"


def get_pricing_version() -> str:
    """Return the global rate snapshot id for rows with no per-model basis.

    Used as the fallback stamp for usage rows that :func:`compute_cost` never
    produced a breakdown for — failure paths and zero-token calls. Returns the
    active catalog snapshot id when the model-catalog overlay is applied, else
    the code ``PRICING_VERSION`` constant. Priced rows instead carry the
    per-model ``pricing_version`` that :func:`compute_cost` derives from the
    rates that billed them.
    """
    snapshot_id = get_active_catalog_snapshot_id()
    return snapshot_id if snapshot_id is not None else PRICING_VERSION


def has_model_pricing(model_name: str) -> bool:
    spec = get_model_spec(model_name)
    return spec is not None and spec.cost_per_1k_tokens is not None


class CostBreakdown(TypedDict):
    """Typed return for :func:`compute_cost` so callers don't have to cast.

    All cost fields are ``float`` USD. ``pricing_version`` stamps which
    rate snapshot produced the numbers. ``pricing_basis.pricing_source``
    records whether this model's rates came from the catalog overlay
    (``"catalog"``) or the code registry (``"code"``).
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
            alias/provider-returned snapshot alias (``"claude-opus-4-6"``,
            ``"gpt-5.4-mini-2026-03-17"``).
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
            Provider-returned snapshot IDs are accepted only when the model
            registry declares that exact alias; adjacent unknown dates still
            fail closed even when the canonical model family has rates.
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

    canonical_id = get_canonical_model_id(model_name)
    canonical_model_name = canonical_id or model_name
    # Per-model basis: a spec object differing from the code-owned spec can only
    # be a catalog override, so it bills the active snapshot's rates and carries
    # that snapshot id. Models the catalog didn't cover bill code rates and carry
    # the code PRICING_VERSION even while a snapshot covers other models —
    # stamping the snapshot id on a code-priced row would claim a repricing that
    # never touched it.
    snapshot_id = get_active_catalog_snapshot_id()
    if canonical_id is not None and snapshot_id is not None and spec is not get_code_model_spec(canonical_id):
        pricing_source = "catalog"
        pricing_version = snapshot_id
    else:
        pricing_source = "code"
        pricing_version = PRICING_VERSION

    return {
        "input_cost_usd": input_cost,
        "output_cost_usd": output_cost,
        "cached_cost_usd": cached_cost,
        "cache_write_cost_usd": cache_write_cost,
        "total_cost_usd": total_cost,
        "pricing_version": pricing_version,
        "pricing_basis": {
            "model_name": canonical_model_name,
            "provider": spec.provider,
            "rate_tier": rate_tier,
            "service_tier": service_tier or "default",
            "billable_input_tokens": billable_input_tokens,
            "long_context_token_threshold": spec.long_context_token_threshold,
            "pricing_version": pricing_version,
            "pricing_source": pricing_source,
        },
    }
