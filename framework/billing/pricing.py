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
- Rates are per model or route; no provider-wide multiplier is assumed.
- ``None`` means the cache operation is unsupported by AgentFlow or its route
  publishes no rate. A non-zero usage counter for that operation fails closed.
- Anthropic: 5-minute writes are 1.25x input and reads are 0.1x input. 1-hour
  writes are 2x input, applied only on top of a published ``cache_write`` rate —
  an unpublished bucket fails closed for both TTLs, because the published rate is
  what proves the model supports cache creation at all.
- xAI publishes cached-read discounts but no separate cache-write operation.
- Google Gemini implicit cache hits use the published cached-read rate. AgentFlow
  does not create explicit cached-content resources, so cache writes are unsupported.
- OpenRouter routes use their source-specific cache rates.

Service tiers:
- ``default`` / ``auto`` use the selected standard/long-context table.
- ``flex`` / ``priority`` require explicit catalog-provided per-model tables.
- ``batch`` is reserved for provider batch accounting and uses catalog tables
  when available, otherwise the provider's published batch multiplier.
Anthropic and Google Gemini provider-batch calls use a published 50% batch
discount over the selected context-window table. xAI batch calls carry exact
provider-reported cost ticks when available, because xAI publishes model-specific
batch discounts rather than a single rate table.
"""

from typing import TypedDict

from framework.llm.model_registry import (
    get_active_catalog_snapshot_id,
    get_canonical_model_id,
    get_code_model_spec,
    get_model_spec,
    is_catalog_model,
)

PRICING_VERSION = "2026-08-22-2"

_OPENAI_DISCOUNTED_SERVICE_TIERS = frozenset({"flex", "batch"})
_OPENAI_KNOWN_SERVICE_TIERS = frozenset({"default", "auto", "standard", "flex", "batch", "priority"})
_PROVIDER_BATCH_DISCOUNT_MULTIPLIERS: dict[str, float] = {
    "anthropic": 0.5,
    "google": 0.5,
    "openai": 0.5,
}
_OPENAI_LONG_CONTEXT_SERVICE_TIERS: dict[str, frozenset[str]] = {
    "openai/gpt-5.5": frozenset({"default", "auto", "standard", "flex", "batch"}),
    "openai/gpt-5.4": frozenset({"default", "auto", "standard", "flex", "batch"}),
    "openai/gpt-5.5-pro": frozenset({"default", "auto", "standard"}),
}
_ANTHROPIC_CACHE_WRITE_PROVIDERS = frozenset({"anthropic", "bedrock"})


def _catalog_service_tier_rates(
    *,
    selected_rates: dict[str, float | None],
    standard_rates: dict[str, float | None],
    rate_tier: str,
    service_tier: str,
    service_tier_rates: dict[str, dict[str, float | None]] | None,
    long_context_service_tier_rates: dict[str, dict[str, float | None]] | None,
) -> tuple[dict[str, float | None], str] | None:
    """Return explicit catalog service-tier rates, or a safe derived long-context discount."""
    if rate_tier == "long_context":
        long_rates = long_context_service_tier_rates or {}
        if service_tier in long_rates:
            return long_rates[service_tier], "catalog_service_tier_long_context"

        # LiteLLM frequently publishes only short-context Flex/Batch keys.
        # Derive the missing long-context tier per rate bucket from the
        # published short-context discount shape instead of applying a stale
        # global multiplier.
        short_rates = (service_tier_rates or {}).get(service_tier)
        if service_tier in _OPENAI_DISCOUNTED_SERVICE_TIERS and short_rates is not None:
            return (
                _derive_long_context_service_rates(
                    selected_rates=selected_rates,
                    standard_rates=standard_rates,
                    short_service_rates=short_rates,
                ),
                "catalog_discount_derived_long_context",
            )
        return None

    short_rates = (service_tier_rates or {}).get(service_tier)
    if short_rates is not None:
        return short_rates, "catalog_service_tier"
    return None


def _has_catalog_long_context_service_tier(
    service_tier: str,
    long_context_service_tier_rates: dict[str, dict[str, float | None]] | None,
) -> bool:
    return service_tier in (long_context_service_tier_rates or {})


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


def _scale_rates(rates: dict[str, float | None], multiplier: float) -> dict[str, float | None]:
    return {key: value * multiplier if value is not None else None for key, value in rates.items()}


def _derive_long_context_service_rates(
    *,
    selected_rates: dict[str, float | None],
    standard_rates: dict[str, float | None],
    short_service_rates: dict[str, float | None],
) -> dict[str, float | None]:
    derived: dict[str, float | None] = {}
    for key, selected_value in selected_rates.items():
        standard_value = standard_rates.get(key)
        short_service_value = short_service_rates.get(key)
        if standard_value is not None and short_service_value is not None and selected_value is not None:
            derived[key] = selected_value * (short_service_value / standard_value)
        else:
            derived[key] = selected_value
    return derived


def _service_tier_rates(
    *,
    spec_provider: str,
    canonical_model_name: str,
    standard_rates: dict[str, float | None],
    selected_rates: dict[str, float | None],
    rate_tier: str,
    service_tier: str | None,
    service_tier_rates: dict[str, dict[str, float | None]] | None,
    long_context_service_tier_rates: dict[str, dict[str, float | None]] | None,
) -> tuple[dict[str, float | None], str]:
    """Return rates adjusted for provider service-tier pricing.

    ``selected_rates`` has already accounted for token-count tiers such as
    OpenAI long-context pricing. Catalog-provided service-tier rates win. Provider
    batch accounting can use published batch multipliers; interactive non-default
    service tiers without catalog rates fail closed instead of guessing.
    """
    normalized_tier = (service_tier or "default").lower()
    if spec_provider == "openai" and normalized_tier not in _OPENAI_KNOWN_SERVICE_TIERS:
        raise KeyError(f"No published OpenAI service-tier pricing for tier: {normalized_tier!r}")

    if (
        spec_provider == "openai"
        and rate_tier == "long_context"
        and not _has_catalog_long_context_service_tier(normalized_tier, long_context_service_tier_rates)
        and normalized_tier not in _OPENAI_LONG_CONTEXT_SERVICE_TIERS.get(canonical_model_name, frozenset())
    ):
        raise KeyError(
            f"No published OpenAI {normalized_tier!r} long-context pricing for model: {canonical_model_name!r}"
        )

    if normalized_tier in {"default", "auto", "standard"}:
        return selected_rates, "standard"

    catalog_rates = _catalog_service_tier_rates(
        selected_rates=selected_rates,
        standard_rates=standard_rates,
        rate_tier=rate_tier,
        service_tier=normalized_tier,
        service_tier_rates=service_tier_rates,
        long_context_service_tier_rates=long_context_service_tier_rates,
    )
    if catalog_rates is not None:
        return catalog_rates

    if normalized_tier == "batch":
        multiplier = _PROVIDER_BATCH_DISCOUNT_MULTIPLIERS.get(spec_provider)
        if multiplier is not None:
            return _scale_rates(selected_rates, multiplier), "provider_batch_discount"

    raise KeyError(
        f"No published {spec_provider!r} {normalized_tier!r} service-tier pricing for model: {canonical_model_name!r}"
    )


def _require_rate(
    rates: dict[str, float | None],
    bucket: str,
    *,
    model_name: str,
    token_count: int | None = None,
) -> float:
    """Return a published rate or fail closed when that bucket is used."""
    rate = rates.get(bucket)
    if rate is not None:
        return rate
    if token_count is None or token_count > 0:
        raise KeyError(f"No published {bucket.replace('_', '-')} pricing for model: {model_name!r}")
    # No tokens in this bucket, so the unpublished rate never applies. Zero is
    # the cost of zero tokens, not a substitute rate — a published 0.0 returns
    # above and stays distinguishable from an unpublished bucket.
    return 0.0


def compute_cost(
    *,
    model_name: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int = 0,
    cache_write_tokens: int = 0,
    service_tier: str | None = None,
    cache_write_ttl: str | None = None,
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
        cache_write_tokens: Cache-creation input tokens. The active model or
            route must publish a cache-write rate when this is non-zero.
        cache_write_ttl: Anthropic prompt-cache TTL that produced the
            cache-write tokens. ``"1h"`` uses Anthropic's 2x input rate;
            omitted/``"5m"`` uses the model's normal ``cache_write`` bucket.
            Both TTLs require a published ``cache_write`` rate.

    Returns:
        :class:`CostBreakdown` with typed ``float`` cost fields plus
        ``pricing_version``.

    Raises:
        KeyError: If the model has no spec, no base pricing, or a non-zero
            cache counter has no published rate. Fail loud — do not silently
            charge zero.
            Provider-returned snapshot IDs are accepted only when the model
            registry declares that exact alias; adjacent unknown dates still
            fail closed even when the canonical model family has rates.
    """
    spec = get_model_spec(model_name)
    if spec is None or spec.cost_per_1k_tokens is None:
        raise KeyError(f"No pricing for model: {model_name!r}")
    standard_rates = spec.cost_per_1k_tokens
    rates = standard_rates
    billable_input_tokens = input_tokens + cached_tokens + cache_write_tokens
    rate_tier = "standard"
    if (
        spec.long_context_token_threshold is not None
        and spec.long_context_cost_per_1k_tokens is not None
        and billable_input_tokens > spec.long_context_token_threshold
    ):
        rates = spec.long_context_cost_per_1k_tokens
        rate_tier = "long_context"

    canonical_id = get_canonical_model_id(model_name)
    canonical_model_name = canonical_id or model_name
    rates, service_tier_pricing = _service_tier_rates(
        spec_provider=spec.provider,
        canonical_model_name=canonical_model_name,
        standard_rates=standard_rates,
        selected_rates=rates,
        rate_tier=rate_tier,
        service_tier=service_tier,
        service_tier_rates=spec.service_tier_cost_per_1k_tokens,
        long_context_service_tier_rates=spec.long_context_service_tier_cost_per_1k_tokens,
    )

    input_rate = _require_rate(rates, "input", model_name=canonical_model_name)
    output_rate = _require_rate(rates, "output", model_name=canonical_model_name)
    cached_rate = _require_rate(rates, "cached", model_name=canonical_model_name, token_count=cached_tokens)
    input_cost = (input_tokens / 1000) * input_rate
    output_cost = (output_tokens / 1000) * output_rate
    cached_cost = (cached_tokens / 1000) * cached_rate
    # A published ``cache_write`` rate is the only signal that the model supports
    # cache creation at all. The 1-hour TTL is a multiplier on that supported
    # operation, so it fails closed on an unpublished bucket just like 5-minute.
    cache_write_rate = _require_rate(
        rates,
        "cache_write",
        model_name=canonical_model_name,
        token_count=cache_write_tokens,
    )
    if spec.provider in _ANTHROPIC_CACHE_WRITE_PROVIDERS and cache_write_ttl == "1h":
        effective_cache_write_rate = input_rate * 2
    else:
        effective_cache_write_rate = cache_write_rate
    cache_write_cost = (cache_write_tokens / 1000) * effective_cache_write_rate
    total_cost = input_cost + output_cost + cached_cost + cache_write_cost

    # Per-model basis: a spec object differing from the code-owned spec can only
    # be a catalog override, so it bills the active snapshot's rates and carries
    # that snapshot id. Models the catalog didn't cover bill code rates and carry
    # the code PRICING_VERSION even while a snapshot covers other models —
    # stamping the snapshot id on a code-priced row would claim a repricing that
    # never touched it.
    snapshot_id = get_active_catalog_snapshot_id()
    if canonical_id is not None and snapshot_id is not None:
        if is_catalog_model(canonical_id):
            # Discovered ids cannot duplicate code-owned ids; set_catalog_model_specs
            # rejects that at install time, so there is no code spec to stamp.
            pricing_source = "catalog"
            pricing_version = snapshot_id
        else:
            code_spec = get_code_model_spec(canonical_id)
            if spec is not code_spec:
                pricing_source = "catalog"
                pricing_version = snapshot_id
            else:
                pricing_source = "code"
                pricing_version = PRICING_VERSION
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
            "service_tier_pricing": service_tier_pricing,
            "cache_write_ttl": cache_write_ttl or "5m",
            # The rate that actually billed this call's cache-write tokens.
            # ``None`` means no cache-write tokens were billed — not "the model
            # publishes no rate", which is a property of the rate table rather
            # than of this call.
            "cache_write_rate_per_1k": effective_cache_write_rate if cache_write_tokens else None,
            "billable_input_tokens": billable_input_tokens,
            "long_context_token_threshold": spec.long_context_token_threshold,
            "pricing_version": pricing_version,
            "pricing_source": pricing_source,
        },
    }
