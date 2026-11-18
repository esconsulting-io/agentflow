from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import config.settings as config_settings
from framework.billing.provider_rate_cards import (
    ProviderRateCard,
    ProviderRateCardMissingEntryError,
    ProviderRateEntry,
    price_provider_rate_card,
)

_MODEL = "bedrock/anthropic.claude-sonnet-4-20250514-v1:0"
_AWS_BEDROCK_RATE_CARD_SOURCE = (
    "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonBedrockFoundationModels/current/index.json"
    " + https://aws.amazon.com/bedrock/pricing/"
)
_SOURCE_VERSION = (
    "AmazonBedrockFoundationModels@2026-08-22T00:00:00Z;"
    "pricing-page-extended-access@2025-12-01;sha256:0123456789abcdef01234567"
)


def _entry(
    meter: str,
    price: str,
    *,
    source_region: str = "us-east-1",
    routing_type: str = "in_region",
    cache_ttl: str | None = None,
) -> ProviderRateEntry:
    dimensions = {
        "long_context_tier": "standard",
        "routing_type": routing_type,
        "service_tier": "default",
        "source_region": source_region,
    }
    if cache_ttl is not None:
        dimensions["cache_ttl"] = cache_ttl
    return ProviderRateEntry(
        model=_MODEL,
        operation="chat_completion",
        meter=meter,
        unit="token",
        unit_size=Decimal("1000000"),
        unit_price=Decimal(price),
        dimensions=dimensions,
    )


def _card(*entries: ProviderRateEntry) -> ProviderRateCard:
    return ProviderRateCard(
        rate_card_id=f"provider-rate-card:test:bedrock:{len(entries)}",
        billing_scope_id=None,
        provider="bedrock",
        source=_AWS_BEDROCK_RATE_CARD_SOURCE,
        source_version=_SOURCE_VERSION,
        currency="USD",
        effective_from=datetime(2026, 8, 22, tzinfo=timezone.utc),
        entries=entries,
    )


def _dimensions(source_region: str, routing_type: str) -> dict[str, str]:
    return {
        "long_context_tier": "standard",
        "routing_type": routing_type,
        "service_tier": "default",
        "source_region": source_region,
    }


def test_bedrock_rate_selection_isolated_by_source_region_and_routing_type():
    card = _card(
        _entry("input_tokens", "3", source_region="us-east-1", routing_type="in_region"),
        _entry("input_tokens", "4", source_region="us-west-2", routing_type="in_region"),
        _entry("input_tokens", "5", source_region="us-east-1", routing_type="geo"),
        _entry("input_tokens", "2.7", source_region="us-east-1", routing_type="global"),
    )

    def unit_price(source_region: str, routing_type: str) -> Decimal:
        charge = price_provider_rate_card(
            rate_card=card,
            model=_MODEL,
            operation="chat_completion",
            request_dimensions=_dimensions(source_region, routing_type),
            meter_quantities={"input_tokens": Decimal("1000000")},
        )
        return charge.lines[0].unit_price

    assert unit_price("us-east-1", "in_region") == Decimal("3")
    assert unit_price("us-west-2", "in_region") == Decimal("4")
    assert unit_price("us-east-1", "geo") == Decimal("5")
    assert unit_price("us-east-1", "global") == Decimal("2.7")

    with pytest.raises(ProviderRateCardMissingEntryError):
        unit_price("eu-west-1", "in_region")
    with pytest.raises(ProviderRateCardMissingEntryError):
        price_provider_rate_card(
            rate_card=card,
            model="bedrock/us.anthropic.claude-sonnet-4-20250514-v1:0",
            operation="chat_completion",
            request_dimensions=_dimensions("us-east-1", "geo"),
            meter_quantities={"input_tokens": Decimal(1)},
        )


@pytest.mark.parametrize(
    "model", ["us.anthropic.claude-sonnet-4-20250514-v1:0", "bedrock/us.anthropic.claude-sonnet-4-20250514-v1:0"]
)
def test_bedrock_served_profile_resolves_using_captured_provider(model):
    from framework.llm.litellm_service import _rate_card_accounting_model_name

    plan = SimpleNamespace(
        rate_card=_card(_entry("input_tokens", "3")),
        operation="chat_completion",
        provider="bedrock",
        pricing_authority="provider_rate_card",
    )
    assert _rate_card_accounting_model_name(model, charge_plan=plan) == _MODEL


@pytest.mark.asyncio
async def test_bedrock_predispatch_requires_complete_route_and_eligible_cache_ttl(monkeypatch):
    from framework.llm import litellm_service

    dimensions = _dimensions("us-east-1", "in_region")
    complete_card = _card(
        _entry("input_tokens", "3"),
        _entry("output_tokens", "15"),
        _entry("cached_input_tokens", "0.3"),
        _entry("cache_write_input_tokens", "3.75", cache_ttl="5m"),
    )
    monkeypatch.setattr(
        config_settings,
        "AGENTFLOW_CONTROL_DATABASE_URL",
        "postgresql+asyncpg://control/agentflow",
    )
    get_rate_card = MagicMock(return_value=complete_card)
    monkeypatch.setattr(litellm_service, "_code_catalog_rate_card", get_rate_card)
    credentials = SimpleNamespace(
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        pricing_authorization="scope_bound",
    )

    plan = await litellm_service.capture_provider_charge_plan(
        model=_MODEL,
        operation="chat_completion",
        credentials=credentials,
        effective_at=datetime.now(timezone.utc),
        request_dimensions=dimensions,
    )
    assert plan.rate_card is complete_card

    get_rate_card.return_value = _card(
        _entry("input_tokens", "3"),
        _entry("cached_input_tokens", "0.3"),
        _entry("cache_write_input_tokens", "3.75", cache_ttl="5m"),
    )
    with pytest.raises(litellm_service.ModelPricingMissingError):
        await litellm_service.capture_provider_charge_plan(
            model=_MODEL,
            operation="chat_completion",
            credentials=credentials,
            effective_at=datetime.now(timezone.utc),
            request_dimensions=dimensions,
        )

    get_rate_card.return_value = _card(
        _entry("input_tokens", "3"),
        _entry("output_tokens", "15"),
        _entry("cached_input_tokens", "0.3"),
        _entry("cache_write_input_tokens", "7.5", cache_ttl="1h"),
    )
    with pytest.raises(litellm_service.ModelPricingMissingError):
        await litellm_service.capture_provider_charge_plan(
            model=_MODEL,
            operation="chat_completion",
            credentials=credentials,
            effective_at=datetime.now(timezone.utc),
            request_dimensions=dimensions,
        )
