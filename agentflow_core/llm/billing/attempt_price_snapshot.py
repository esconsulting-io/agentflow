"""Select the rates to record from a provider card before dispatch."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal

from agentflow_core.llm.billing.bedrock_billing_dimensions import bedrock_pricing_model_id
from agentflow_core.llm.billing.provider_rate_cards import (
    DYNAMIC_PROVIDER_RATE_DIMENSIONS,
    ProviderRateCard,
    ProviderRateCardAmbiguityError,
    ProviderRateEntry,
    canonical_provider_rate_card_model_id,
)
from agentflow_core.usage_contracts.attempt_price_snapshot import (
    AttemptPriceRate,
    AttemptPriceSnapshot,
    _exact_dimensions,
)
from agentflow_core.usage_contracts.execution_charges import require_exact_string


def snapshot_provider_rate_card(
    *,
    rate_card: ProviderRateCard,
    model_name: str,
    operation: str,
    request_dimensions: Mapping[str, str],
    ceiling_usd: Decimal,
    conservative: bool,
    preserve_exact_bedrock_model: bool = False,
) -> AttemptPriceSnapshot:
    """Copy the applicable part of a rate card into tenant-local attempt evidence."""

    exact_operation = require_exact_string(operation, field_name="operation")
    # Bedrock cards use foundation-model keys; routing remains a separate
    # price dimension. Preserve the actual dispatch profile in the snapshot.
    pricing_model = (
        bedrock_pricing_model_id(model_name)
        if rate_card.provider == "bedrock" and not preserve_exact_bedrock_model
        else model_name
    )
    exact_model = canonical_provider_rate_card_model_id(
        rate_card=rate_card,
        model=pricing_model,
        operation=exact_operation,
    )
    dimensions = dict(_exact_dimensions(request_dimensions, field_name="request_dimensions"))
    entries = rate_card.entries_for_model_operation(exact_model, exact_operation)
    meters = sorted({entry.meter for entry in entries})
    selected_rates: list[ProviderRateEntry] = []
    for meter in meters:
        candidates = [
            entry
            for entry in entries
            if entry.meter == meter
            and all(
                dimensions.get(key) == value if key in dimensions else key in DYNAMIC_PROVIDER_RATE_DIMENSIONS
                for key, value in entry.dimensions.items()
            )
        ]
        if not candidates:
            # Optional meters can be published only for a route dimension this
            # request did not select. They must not make an otherwise priceable
            # request fail; required-meter completeness is owned by preflight.
            continue

        # A dynamic dimension may only become knowable after the provider has
        # accepted the request (for example the long-context tier selected from
        # final billable input, or the cache TTL actually used). Preserve one
        # most-specific candidate for every still-possible dynamic assignment.
        grouped: dict[tuple[tuple[str, str], ...], list[ProviderRateEntry]] = {}
        for entry in candidates:
            unresolved_assignment = tuple(
                sorted(
                    (key, value)
                    for key, value in entry.dimensions.items()
                    if key in DYNAMIC_PROVIDER_RATE_DIMENSIONS and key not in dimensions
                )
            )
            grouped.setdefault(unresolved_assignment, []).append(entry)
        for unresolved_assignment, group in grouped.items():
            specificity = max(len(entry.dimensions) for entry in group)
            most_specific = [entry for entry in group if len(entry.dimensions) == specificity]
            if len(most_specific) != 1:
                raise ProviderRateCardAmbiguityError(
                    f"Provider rate card {rate_card.rate_card_id!r} meter {meter!r} has equally specific "
                    f"matching entries for model {exact_model!r}, operation {exact_operation!r}, "
                    f"and unresolved dimensions {dict(unresolved_assignment)!r}"
                )
            selected_rates.append(most_specific[0])

    selected = tuple(selected_rates)
    if not selected:
        raise ValueError("rate card has no prices applicable to the attempt")
    return AttemptPriceSnapshot(
        provider=rate_card.provider,
        model_name=model_name,
        operation=operation,
        currency=rate_card.currency,
        pricing_source=rate_card.source,
        source_reference=rate_card.rate_card_id,
        source_version=rate_card.source_version,
        source_effective_at=rate_card.effective_from,
        source_digest=rate_card.digest,
        request_dimensions=request_dimensions,
        rates=tuple(
            AttemptPriceRate(
                meter=entry.meter,
                unit=entry.unit,
                unit_size=entry.unit_size,
                unit_price=entry.unit_price,
                rate_entry_id=entry.digest,
                dimensions=entry.dimensions,
            )
            for entry in selected
        ),
        conservative=conservative,
        ceiling_usd=ceiling_usd,
    )
