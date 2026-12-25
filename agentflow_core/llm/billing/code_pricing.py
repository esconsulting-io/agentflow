"""Reviewed code prices, captured without database or provider pricing I/O."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json

from agentflow_core.llm.billing.bedrock_billing_dimensions import bedrock_pricing_model_id
from agentflow_core.llm.billing.extension_model_pricing_authority import (
    ExtensionModelPricingNotEffectiveError,
    ExtensionModelPricingProvenanceMismatchError,
    build_extension_model_spec_rate_card,
    select_extension_model_pricing_authority,
)
from agentflow_core.llm.billing.model_spec_pricing import model_spec_rate_card_entries
from agentflow_core.llm.billing.provider_rate_cards import (
    ProviderRateCard,
    ProviderRateCardMissingEntryError,
    ProviderRateEntry,
)
from agentflow_core.llm.model_registry import (
    get_canonical_model_id,
    get_code_catalog_digest,
    get_code_catalog_metadata,
    get_code_model_spec,
)
from agentflow_core.llm.operation_catalog import OPERATION_CATALOG_DIGEST, OPERATION_EFFECTIVE_FROM, OPERATION_PRICES


def _published_rate(rate: Decimal | None) -> Decimal:
    if rate is None:  # An unpublished bucket: the same error ProviderRateEntry raises for a missing price.
        raise TypeError("unit_price must be a Decimal")
    return rate


def code_catalog_rate_card(*, model: str, provider: str, operation: str = "chat_completion") -> ProviderRateCard:
    """Materialize an immutable schedule; historical scope policy cannot select rates."""
    canonical = get_canonical_model_id(model) or model
    try:
        selection = select_extension_model_pricing_authority(
            model_id=canonical, operation=operation, effective_at=datetime.now(timezone.utc)
        )
        if selection is not None:
            card = build_extension_model_spec_rate_card(
                model_id=canonical, operation=operation, provenance=selection.provenance
            )
            if card is None:
                raise ProviderRateCardMissingEntryError(f"No reviewed extension price for {model!r}")
            return card
    except (ExtensionModelPricingNotEffectiveError, ExtensionModelPricingProvenanceMismatchError) as exc:
        raise ProviderRateCardMissingEntryError(f"No effective reviewed extension price for {model!r}") from exc
    if operation == "decision":
        spec = get_code_model_spec(canonical)
        if not spec.decision_question_types or spec.cost_per_1k_tokens is None:
            raise ProviderRateCardMissingEntryError(f"No reviewed decision price for {model!r}")
        rates = spec.cost_per_1k_tokens
        entries = tuple(
            ProviderRateEntry(
                model=canonical,
                operation=operation,
                meter=meter,
                unit="token",
                unit_size=Decimal(1000),
                unit_price=_published_rate(rates[bucket]),
            )
            for meter, bucket in (("input_tokens", "input"), ("output_tokens", "output"))
        )
        version = get_code_catalog_digest()
        effective_from = datetime.fromisoformat(get_code_catalog_metadata()["captured_at"]).replace(tzinfo=timezone.utc)
    elif operation in {"chat_completion", "image_generation"}:
        try:
            spec = get_code_model_spec(canonical)
        except KeyError as exc:
            raise ProviderRateCardMissingEntryError(f"No reviewed code price for {model!r}") from exc
        priced_model = bedrock_pricing_model_id(model) if provider == "bedrock" else canonical
        if operation == "image_generation":
            if spec.image_generation is None or spec.cost_per_1k_tokens is None:
                raise ProviderRateCardMissingEntryError(f"No reviewed image price for {model!r}")
            prices = {
                "input_tokens": spec.cost_per_1k_tokens["input"],
                "output_tokens": spec.cost_per_1k_tokens["output"],
                "output_image_tokens": Decimal(spec.image_generation.image_output_cost_per_1k_tokens),
            }
            entries = tuple(
                ProviderRateEntry(
                    model=canonical,
                    operation=operation,
                    meter=meter,
                    unit="token",
                    unit_size=Decimal(1000),
                    unit_price=price,
                )
                for meter, price in prices.items()
            )
        else:
            entries = model_spec_rate_card_entries(model=priced_model, spec=spec)
        version = get_code_catalog_digest()
        effective_from = datetime.fromisoformat(get_code_catalog_metadata()["captured_at"]).replace(tzinfo=timezone.utc)
    else:
        price = OPERATION_PRICES.get(canonical)
        if price is None or price.operation != operation:
            raise ProviderRateCardMissingEntryError(f"No reviewed code price for {model!r} operation {operation!r}")
        entries = (
            ProviderRateEntry(
                model=canonical,
                operation=operation,
                meter=price.meter,
                unit=price.unit,
                unit_size=price.unit_size,
                unit_price=price.unit_price,
            ),
        )
        version = OPERATION_CATALOG_DIGEST
        effective_from = OPERATION_EFFECTIVE_FROM
    # Extension definitions are outside the core JSON digest. Include the exact
    # effective entries so changing an extension price also changes this identity.
    version = hashlib.sha256(
        json.dumps(
            {
                "catalog": version,
                "model": canonical,
                "operation": operation,
                "entries": [entry.canonical_payload() for entry in entries],
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    return ProviderRateCard(
        rate_card_id=f"code-catalog:{version}:{canonical}:{operation}",
        billing_scope_id=None,
        provider=provider,
        source="code_model_catalog",
        source_version=version,
        currency="USD",
        effective_from=effective_from,
        entries=entries,
    )
