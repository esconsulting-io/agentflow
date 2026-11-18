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
  publishes no rate. A non-zero usage counter for an unpublished cache operation
  bills at the bucket's conservative ceiling (see
  ``_CONSERVATIVE_CACHE_RATE_MULTIPLIERS``) and logs
  ``billing.cache_rate_estimated``; ``input``/``output`` have no ceiling to
  fall back on and still fail closed.
- Anthropic: 5-minute writes are 1.25x input and reads are 0.1x input. 1-hour
  writes are 2x input, priced exactly only on top of a published ``cache_write``
  rate — the published rate is what proves the model supports cache creation at
  all. An unpublished bucket reaches the same 2x number through the conservative
  ceiling and logs the estimate, never billing it as a published price.
- xAI publishes cached-read discounts but no separate cache-write operation.
- Google Gemini implicit cache hits use the published cached-read rate. AgentFlow
  does not create explicit cached-content resources, so cache writes are unsupported.
- OpenRouter routes use their source-specific cache rates.

Service tiers:
- ``default`` / ``auto`` use the selected standard/long-context table.
- ``flex`` / ``priority`` require explicit catalog-provided per-model tables.
- ``batch`` is reserved for provider batch accounting and uses catalog tables
  when available, otherwise the provider's published batch multiplier.
Gemini models that Google lists with a Batch table carry that table in the
catalog, because Google halves batch input and output but publishes the batch
cache price per model. Anthropic provider-batch calls, and Google models without
a catalog batch table, use a 50% batch discount over the selected context-window
table. xAI batch calls carry exact provider-reported cost ticks when available, because xAI publishes model-specific
batch discounts rather than a single rate table.
"""

from collections.abc import Mapping
from decimal import ROUND_UP, Decimal
from fractions import Fraction
from typing import Literal, TypedDict

from framework.billing.execution_charges import BillableLineItem, ExecutionCharge, as_estimated_ceiling
from framework.llm.model_registry import (
    ModelSpec,
    RateTable,
    ServiceTierRateTables,
    canonical_rate_string,
    get_active_catalog_snapshot_id,
    get_canonical_model_id,
    get_code_model_spec,
    get_model_spec,
    is_catalog_model,
    serialize_rate_table,
)
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

PRICING_VERSION = "2026-11-17-2"

_OPENAI_DISCOUNTED_SERVICE_TIERS = frozenset({"flex", "batch"})
_OPENAI_KNOWN_SERVICE_TIERS = frozenset({"default", "auto", "standard", "flex", "batch", "priority"})
_PROVIDER_BATCH_DISCOUNT_MULTIPLIERS: dict[str, Decimal] = {
    "anthropic": Decimal("0.5"),
    "google": Decimal("0.5"),
    "openai": Decimal("0.5"),
}
_OPENAI_LONG_CONTEXT_SERVICE_TIERS: dict[str, frozenset[str]] = {
    "openai/gpt-6-astra": frozenset({"default", "auto", "standard", "flex", "batch"}),
    "openai/gpt-6.1-sol": frozenset({"default", "auto", "standard", "flex", "batch"}),
    "openai/gpt-6-luna": frozenset({"default", "auto", "standard", "flex", "batch"}),
    "openai/gpt-6.2-astra": frozenset({"default", "auto", "standard", "batch"}),
    "openai/gpt-6.2-sol": frozenset({"default", "auto", "standard", "batch"}),
    "openai/gpt-6.1-terra": frozenset({"default", "auto", "standard", "flex", "batch"}),
    "openai/gpt-5.6-sol": frozenset({"default", "auto", "standard", "batch"}),
    "openai/gpt-5.6-terra": frozenset({"default", "auto", "standard", "batch"}),
    "openai/gpt-5.6-luna": frozenset({"default", "auto", "standard", "batch"}),
    "openai/gpt-5.5": frozenset({"default", "auto", "standard", "flex", "batch"}),
    "openai/gpt-5.4": frozenset({"default", "auto", "standard", "flex", "batch"}),
    "openai/gpt-5.5-pro": frozenset({"default", "auto", "standard", "batch"}),
}
_ANTHROPIC_CACHE_WRITE_PROVIDERS = frozenset({"anthropic", "bedrock"})
CacheBucket = Literal["cached", "cache_write"]
# Anthropic's published 1-hour cache-write rate, as a multiple of input. One
# owner: it is both the exact price of a 1h write on a model that publishes
# cache creation, and -- being the priciest published cache write anywhere --
# the conservative ceiling for an unpublished cache-write bucket.
_ANTHROPIC_1H_CACHE_WRITE_INPUT_MULTIPLIER = Decimal(2)
# Ceiling of each cache bucket expressed as a multiple of the model's input rate.
# A cached read is a discount on an input token, so a full input token is its
# strict upper bound. Billing an unpublished bucket at its ceiling can only
# overstate spend, never understate it.
_CONSERVATIVE_CACHE_RATE_MULTIPLIERS: Mapping[CacheBucket, Decimal] = {
    "cached": Decimal(1),
    "cache_write": _ANTHROPIC_1H_CACHE_WRITE_INPUT_MULTIPLIER,
}


def conservative_cache_rate(bucket: CacheBucket, *, input_rate: Decimal) -> Decimal:
    """Return the ceiling price of one unpublished cache bucket.

    One owner for the ceiling, shared by the two places an unpublished bucket
    can surface: :func:`compute_cost`, which prices against the model registry,
    and provider rate-card settlement, where the captured card simply has no
    entry for a bucket the provider does not publish. Both must reach the same
    number and both must flag the result as an estimate rather than a price.
    """
    return input_rate * _CONSERVATIVE_CACHE_RATE_MULTIPLIERS[bucket]


def _catalog_service_tier_rates(
    *,
    selected_rates: RateTable,
    standard_rates: RateTable,
    rate_tier: str,
    service_tier: str,
    service_tier_rates: ServiceTierRateTables | None,
    long_context_service_tier_rates: ServiceTierRateTables | None,
) -> tuple[RateTable, str] | None:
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
    long_context_service_tier_rates: ServiceTierRateTables | None,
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

    All cost fields are ``Decimal`` USD so published-rate arithmetic and exact
    provider receipts use the same lossless path. ``execution_charge`` is the
    authoritative factual charge; the fixed numeric component fields remain
    compatibility projections for existing reporting. ``pricing_version`` stamps which
    rate snapshot produced the numbers. ``pricing_basis.pricing_source``
    records whether this model's rates came from the catalog overlay
    (``"catalog"``) or the code registry (``"code"``). ``cost_source`` is
    the normalized accounting label used by downstream reporting: calculated
    rows use ``"published_rate"`` and provider receipts
    use ``"provider_reported_total"``.

    A cache bucket billed at a conservative substitute rate because the model
    published none is reported by the ``billing.cache_rate_estimated`` warning,
    which carries the model, bucket, token count, and both rates, and by
    ``execution_charge.source == "estimated_ceiling"`` — the charge itself
    carries the fact that part of it is a bound rather than a published price.
    """

    input_cost_usd: Decimal
    output_cost_usd: Decimal
    cached_cost_usd: Decimal
    cache_write_cost_usd: Decimal
    total_cost_usd: Decimal
    pricing_version: str
    pricing_basis: dict[str, object]
    execution_charge: ExecutionCharge


_LEGACY_COST_COMPONENT_FIELDS = (
    "input_cost_usd",
    "output_cost_usd",
    "cached_cost_usd",
    "cache_write_cost_usd",
)


def apply_provider_reported_total_cost(
    breakdown: CostBreakdown,
    *,
    total_cost_usd: int | Decimal,
    source: str,
    reference: str | None = None,
) -> CostBreakdown:
    """Replace computed spend with a provider-reported exact request charge.

    Provider totals can include request, media, tool, routing, or other fees
    that token-rate arithmetic cannot represent. Record that fact as one
    ``provider_request_total`` line. Legacy token component fields are zero
    because the provider did not report that allocation; they are never
    estimated or redistributed.
    """
    if (
        isinstance(total_cost_usd, bool)
        or not isinstance(total_cost_usd, (int, Decimal))
        or not Decimal(str(total_cost_usd)).is_finite()
        or total_cost_usd < 0
    ):
        raise ValueError("Provider-reported cost must be a finite non-negative USD amount")
    if type(source) is not str or not source or source != source.strip():
        raise ValueError("Provider-reported cost source must be a non-empty, unpadded string")
    if reference is not None and (type(reference) is not str or not reference or reference != reference.strip()):
        raise ValueError("Provider-reported receipt reference must be a non-empty, unpadded string")
    provider_total = Decimal(total_cost_usd)
    for field in _LEGACY_COST_COMPONENT_FIELDS:
        breakdown[field] = Decimal(0)
    breakdown["total_cost_usd"] = provider_total
    receipt_dimensions = {
        key: str(value)
        for key in ("model_name", "provider", "service_tier")
        if (value := breakdown["pricing_basis"].get(key)) is not None
    }
    breakdown["execution_charge"] = ExecutionCharge(
        source="provider_receipt",
        source_reference=reference or source,
        currency="USD",
        lines=(
            BillableLineItem(
                meter="provider_request_total",
                quantity=Decimal(1),
                unit="request",
                unit_size=Decimal(1),
                unit_price=provider_total,
                amount=provider_total,
                dimensions=receipt_dimensions,
            ),
        ),
        total=provider_total,
    )
    breakdown["pricing_basis"] = {
        **breakdown["pricing_basis"],
        "request_cost_status": "complete",
        "cost_source": "provider_reported_total",
        "provider_reported_cost_source": source,
    }
    if reference is not None:
        breakdown["pricing_basis"]["provider_reported_receipt_reference"] = reference
    return breakdown


def _scale_rates(rates: RateTable, multiplier: Decimal) -> RateTable:
    """Scale every published rate, leaving unpublished buckets unpublished.

    A discount on a rate the provider never published is not a rate; it stays
    ``None`` so the cache-ceiling path still flags it as an estimate.
    """
    return {key: None if value is None else value * multiplier for key, value in rates.items()}


# Derived service-tier rates are the one place a rate is computed by division
# rather than read from a published table, so a ratio like 2/3 has no exact
# decimal form. Rounding up at this scale keeps the derivation conservative --
# it can only overstate the discounted rate, never understate the charge -- and
# gives every downstream amount a terminating decimal to multiply.
_DERIVED_RATE_DECIMAL_PLACES = 12
_DERIVED_RATE_QUANTUM = Decimal(1).scaleb(-_DERIVED_RATE_DECIMAL_PLACES)


def _exact_ratio_rate(*, selected: Decimal, short_service: Decimal, standard: Decimal) -> Decimal:
    """Return ``selected * short_service / standard`` as a terminating decimal."""
    if standard == 0:
        # No discount shape to read off a zero standard rate; the selected rate
        # is already the published number for this bucket.
        return selected
    ratio = Fraction(selected) * Fraction(short_service) / Fraction(standard)
    denominator = ratio.denominator
    for factor in (2, 5):
        while denominator % factor == 0:
            denominator //= factor
    if denominator == 1:
        return Decimal(ratio.numerator) / Decimal(ratio.denominator)
    return (Decimal(ratio.numerator) / Decimal(ratio.denominator)).quantize(_DERIVED_RATE_QUANTUM, rounding=ROUND_UP)


def _derive_long_context_service_rates(
    *,
    selected_rates: RateTable,
    standard_rates: RateTable,
    short_service_rates: RateTable,
) -> RateTable:
    derived: RateTable = {}
    for key, selected_value in selected_rates.items():
        standard_value = standard_rates.get(key)
        short_service_value = short_service_rates.get(key)
        if standard_value is not None and short_service_value is not None and selected_value is not None:
            derived[key] = _exact_ratio_rate(
                selected=selected_value,
                short_service=short_service_value,
                standard=standard_value,
            )
        else:
            derived[key] = selected_value
    return derived


def select_model_spec_context_rates(
    *,
    spec: ModelSpec,
    billable_input_tokens: int | Decimal,
) -> tuple[RateTable, Literal["standard", "long_context"]]:
    """Select the exact ModelSpec context-window table for one request."""
    if spec.cost_per_1k_tokens is None:
        raise KeyError(f"ModelSpec {spec.name!r} has no base pricing")
    if (
        spec.long_context_token_threshold is not None
        and spec.long_context_cost_per_1k_tokens is not None
        and billable_input_tokens > spec.long_context_token_threshold
    ):
        return spec.long_context_cost_per_1k_tokens, "long_context"
    return spec.cost_per_1k_tokens, "standard"


def select_service_tier_rates(
    *,
    spec_provider: str,
    canonical_model_name: str,
    standard_rates: RateTable,
    selected_rates: RateTable,
    rate_tier: str,
    service_tier: str | None,
    service_tier_rates: ServiceTierRateTables | None,
    long_context_service_tier_rates: ServiceTierRateTables | None,
) -> tuple[RateTable, str]:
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


def _require_rate(rates: RateTable, bucket: str, *, model_name: str) -> Decimal:
    """Return a published rate or fail closed.

    Used for ``input`` and ``output`` only: a model missing either is simply
    unpriced, and no other published number bounds what it costs.
    """
    rate = rates.get(bucket)
    if rate is None:
        raise KeyError(f"No published {bucket.replace('_', '-')} pricing for model: {model_name!r}")
    return rate


def _cache_rate(
    rates: RateTable,
    bucket: CacheBucket,
    *,
    model_name: str,
    token_count: int,
    input_rate: Decimal,
) -> tuple[Decimal, bool]:
    """Return the cache rate and whether it is a conservative ceiling.

    Failing the call would land after the tokens were already spent, so an
    unpublished cache bucket bills at ``_CONSERVATIVE_CACHE_RATE_MULTIPLIERS``
    times the input rate — a strict overestimate — and logs
    ``billing.cache_rate_estimated`` with the model, bucket, token count, and
    both rates, so the substitution is auditable. The catalog retains
    code-published cache rates across refreshes, so reaching this path means a
    genuinely unpriced cache bucket.

    The second element is what keeps the estimate from disappearing into the
    number: it flags the resulting :class:`ExecutionCharge` as
    ``estimated_ceiling`` rather than letting a bound be settled as a published
    ``rate_card`` price.
    """
    rate = rates.get(bucket)
    if rate is not None:
        return rate, False
    if token_count <= 0:
        # No tokens in this bucket, so the unpublished rate never applies. Zero is
        # the cost of zero tokens, not a substitute rate — a published 0 returns
        # above and stays distinguishable from an unpublished bucket.
        return Decimal(0), False
    multiplier = _CONSERVATIVE_CACHE_RATE_MULTIPLIERS[bucket]
    substitute_rate = input_rate * multiplier
    logger.warning(
        f"No published {bucket.replace('_', '-')} rate for {model_name!r}; billing {token_count} tokens at "
        f"{multiplier}x the input rate instead of failing the call after the spend",
        event="billing.cache_rate_estimated",
        data={
            "model": model_name,
            "bucket": bucket,
            "tokens": token_count,
            "substitute_rate_per_1k": canonical_rate_string(substitute_rate),
            "input_rate_per_1k": canonical_rate_string(input_rate),
            "input_rate_multiplier": canonical_rate_string(multiplier),
        },
    )
    return substitute_rate, True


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
        cached_tokens: Cached-read input tokens (discounted rate, or the full
            input rate when the model publishes no cached rate).
        cache_write_tokens: Cache-creation input tokens. When the active model
            or route publishes no cache-write rate these bill at 2x input.
        cache_write_ttl: Anthropic prompt-cache TTL that produced the
            cache-write tokens. ``"1h"`` uses Anthropic's 2x input rate;
            omitted/``"5m"`` uses the model's normal ``cache_write`` bucket.
            A published ``cache_write`` rate makes either TTL an exact price;
            without one the bucket bills at its conservative ceiling and logs
            ``billing.cache_rate_estimated``.

    Returns:
        :class:`CostBreakdown` with exact ``Decimal`` cost fields,
        ``pricing_version``, ``pricing_basis``, and the authoritative
        ``execution_charge``. That charge's source is ``estimated_ceiling``
        whenever any cache bucket priced at its conservative ceiling instead of
        a published rate, and ``rate_card`` otherwise.

    Raises:
        KeyError: If the model has no spec, no base pricing, or no published
            ``input``/``output`` rate. Fail loud — do not silently charge zero.
            Provider-returned snapshot IDs are accepted only when the model
            registry declares that exact alias; adjacent unknown dates still
            fail closed even when the canonical model family has rates.
    """
    spec = get_model_spec(model_name)
    if spec is None or spec.cost_per_1k_tokens is None:
        raise KeyError(f"No pricing for model: {model_name!r}")
    standard_rates = spec.cost_per_1k_tokens
    billable_input_tokens = input_tokens + cached_tokens + cache_write_tokens
    rates, rate_tier = select_model_spec_context_rates(
        spec=spec,
        billable_input_tokens=billable_input_tokens,
    )

    canonical_id = get_canonical_model_id(model_name)
    canonical_model_name = canonical_id or model_name
    rates, service_tier_pricing = select_service_tier_rates(
        spec_provider=spec.provider,
        canonical_model_name=canonical_model_name,
        standard_rates=standard_rates,
        selected_rates=rates,
        rate_tier=rate_tier,
        service_tier=service_tier,
        service_tier_rates=spec.service_tier_cost_per_1k_tokens,
        long_context_service_tier_rates=spec.long_context_service_tier_cost_per_1k_tokens,
    )

    token_rate_unit = Decimal(1000)
    input_rate = _require_rate(rates, "input", model_name=canonical_model_name)
    output_rate = _require_rate(rates, "output", model_name=canonical_model_name)
    cached_rate, cached_estimated = _cache_rate(
        rates,
        "cached",
        model_name=canonical_model_name,
        token_count=cached_tokens,
        input_rate=input_rate,
    )
    input_cost = Decimal(input_tokens) * input_rate / token_rate_unit
    output_cost = Decimal(output_tokens) * output_rate / token_rate_unit
    cached_cost = Decimal(cached_tokens) * cached_rate / token_rate_unit
    # A published ``cache_write`` rate is the only signal that the model supports
    # cache creation at all, so it is what makes the 1-hour TTL an exact published
    # price (2x input) rather than a derivation. Without it the bucket falls to the
    # conservative ceiling below — the same 2x number, but flagged estimated rather
    # than silently charged as published.
    if (
        spec.provider in _ANTHROPIC_CACHE_WRITE_PROVIDERS
        and cache_write_ttl == "1h"
        and rates.get("cache_write") is not None
    ):
        effective_cache_write_rate = input_rate * _ANTHROPIC_1H_CACHE_WRITE_INPUT_MULTIPLIER
        cache_write_estimated = False
    else:
        effective_cache_write_rate, cache_write_estimated = _cache_rate(
            rates,
            "cache_write",
            model_name=canonical_model_name,
            token_count=cache_write_tokens,
            input_rate=input_rate,
        )
    cache_write_cost = Decimal(cache_write_tokens) * effective_cache_write_rate / token_rate_unit
    total_cost = input_cost + output_cost + cached_cost + cache_write_cost
    priced_at_ceiling = cached_estimated or cache_write_estimated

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

    pricing_basis: dict[str, object] = {
        "model_name": canonical_model_name,
        "provider": spec.provider,
        "rate_tier": rate_tier,
        "service_tier": service_tier or "default",
        "service_tier_pricing": service_tier_pricing,
        "cache_write_ttl": cache_write_ttl or "5m",
        # The rate that actually billed this call's cache-write tokens.
        # ``None`` means no cache-write tokens were billed — not "the model
        # publishes no rate", which is a property of the rate table rather
        # than of this call, and is visible in ``rate_card_per_1k_usd``.
        "cache_write_rate_per_1k": (canonical_rate_string(effective_cache_write_rate) if cache_write_tokens else None),
        "rate_card_per_1k_usd": serialize_rate_table(rates),
        "billable_input_tokens": billable_input_tokens,
        "long_context_token_threshold": spec.long_context_token_threshold,
        "pricing_version": pricing_version,
        "pricing_source": pricing_source,
        "cost_source": "estimated_ceiling" if priced_at_ceiling else "published_rate",
    }
    common_dimensions = {
        "model": canonical_model_name,
        "provider": spec.provider,
        "rate_tier": rate_tier,
        "service_tier": service_tier or "default",
    }
    execution_charge = ExecutionCharge(
        source="rate_card",
        source_reference=pricing_version,
        currency="USD",
        lines=(
            BillableLineItem(
                meter="input_tokens",
                quantity=Decimal(input_tokens),
                unit="token",
                unit_size=token_rate_unit,
                unit_price=input_rate,
                amount=input_cost,
                dimensions=common_dimensions,
            ),
            BillableLineItem(
                meter="output_tokens",
                quantity=Decimal(output_tokens),
                unit="token",
                unit_size=token_rate_unit,
                unit_price=output_rate,
                amount=output_cost,
                dimensions=common_dimensions,
            ),
            BillableLineItem(
                meter="cached_input_tokens",
                quantity=Decimal(cached_tokens),
                unit="token",
                unit_size=token_rate_unit,
                unit_price=cached_rate,
                amount=cached_cost,
                dimensions=common_dimensions,
            ),
            BillableLineItem(
                meter="cache_write_input_tokens",
                quantity=Decimal(cache_write_tokens),
                unit="token",
                unit_size=token_rate_unit,
                unit_price=effective_cache_write_rate,
                amount=cache_write_cost,
                dimensions={**common_dimensions, "cache_write_ttl": cache_write_ttl or "5m"},
            ),
        ),
        total=total_cost,
    )
    # A charge that priced any bucket at its conservative ceiling is a bound, not
    # a published price. Re-flagging it keeps that fact on the charge, its digest,
    # and the persisted row, so settlement can never present it as rate_card.
    if priced_at_ceiling:
        execution_charge = as_estimated_ceiling(execution_charge)

    return {
        "input_cost_usd": input_cost,
        "output_cost_usd": output_cost,
        "cached_cost_usd": cached_cost,
        "cache_write_cost_usd": cache_write_cost,
        "total_cost_usd": total_cost,
        "pricing_version": pricing_version,
        "pricing_basis": pricing_basis,
        "execution_charge": execution_charge,
    }
