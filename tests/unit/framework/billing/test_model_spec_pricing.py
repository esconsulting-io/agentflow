"""Production contracts for adapting code-owned ``ModelSpec`` pricing."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from framework.billing.model_spec_pricing import model_spec_rate_card_entries
from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry, price_provider_rate_card
from framework.llm.litellm_service import _code_catalog_rate_card, _preflight_provider_rate_card
from framework.llm.model_registry import (
    ModelSpec,
    get_model_spec,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_EFFECTIVE_AT = datetime(2026, 9, 3, tzinfo=timezone.utc)


def _spec(model: str) -> ModelSpec:
    spec = get_model_spec(model)
    assert spec is not None
    return spec


def _card(*, model: str) -> ProviderRateCard:
    spec = _spec(model)
    return ProviderRateCard(
        rate_card_id=f"test:{model}",
        billing_scope_id=None,
        provider=spec.provider,
        source="test",
        source_version="test",
        currency="USD",
        effective_from=_EFFECTIVE_AT,
        entries=model_spec_rate_card_entries(model=model, spec=spec),
    )


@pytest.mark.parametrize(
    ("rates", "expected"),
    [
        pytest.param(
            {"input": "0.004", "output": "0.012", "cached": "0.001", "cache_write": "0.007"},
            {
                "input_tokens": Decimal("0.004"),
                "output_tokens": Decimal("0.012"),
                "cached_input_tokens": Decimal("0.001"),
                "cache_write_input_tokens": Decimal("0.007"),
            },
            id="priced-buckets",
        ),
        pytest.param(
            {"input": "0.004", "output": "0.012", "cached": None, "cache_write": None},
            {"input_tokens": Decimal("0.004"), "output_tokens": Decimal("0.012")},
            id="unpublished-cache-buckets",
        ),
        pytest.param(
            {"input": "0", "output": "0", "cached": "0", "cache_write": "0"},
            {
                "input_tokens": Decimal("0"),
                "output_tokens": Decimal("0"),
                "cached_input_tokens": Decimal("0"),
                "cache_write_input_tokens": Decimal("0"),
            },
            id="free-buckets",
        ),
    ],
)
def test_model_spec_schedule_preserves_exact_base_rates(rates, expected) -> None:
    model = "openai/gpt-5.6-luna"
    spec = replace(_spec(model), cost_per_1k_tokens=rates)
    entries = model_spec_rate_card_entries(model=model, spec=spec)
    base_entries = [
        entry for entry in entries if entry.dimensions == {"long_context_tier": "standard", "service_tier": "default"}
    ]
    assert len(base_entries) == len(expected)
    assert {entry.meter: entry.unit_price for entry in base_entries} == expected


def test_model_spec_schedule_publishes_exact_long_context_rates() -> None:
    """Fails when the schedule loses the registry's long-context boundary or prices."""
    model = "openai/gpt-5.5"

    entries = model_spec_rate_card_entries(model=model, spec=_spec(model))
    long_context = {
        entry.meter: entry.unit_price
        for entry in entries
        if entry.dimensions == {"long_context_tier": "above_272000_tokens", "service_tier": "default"}
    }

    assert long_context == {
        "cached_input_tokens": Decimal("0.001"),
        "input_tokens": Decimal("0.01"),
        "output_tokens": Decimal("0.045"),
    }


@pytest.mark.parametrize(
    ("model", "provider", "expected_input_rate"),
    [
        ("anthropic/claude-sonnet-4-5-20250929", "anthropic", Decimal("0.0015")),
        ("openai/gpt-5.4", "openai", Decimal("0.00125")),
        ("gemini/gemini-3.5-flash-lite", "google", Decimal("0.00015")),
    ],
)
def test_local_development_batch_requests_are_priceable(
    model: str,
    provider: str,
    expected_input_rate: Decimal,
) -> None:
    """Fails when a provider batch cannot capture a local-development charge plan."""
    card = _code_catalog_rate_card(
        model=model,
        provider=provider,
        operation="chat_completion",
    )

    dimensions = _preflight_provider_rate_card(
        rate_card=card,
        model=model,
        operation="chat_completion",
        request_dimensions={"long_context_tier": "standard", "service_tier": "batch"},
    )
    charge = price_provider_rate_card(
        rate_card=card,
        model=model,
        operation="chat_completion",
        request_dimensions=dimensions,
        meter_quantities={"input_tokens": Decimal(1000)},
    )

    assert dimensions == {"long_context_tier": "standard", "service_tier": "batch"}
    assert charge.lines[0].unit_price == expected_input_rate
    assert charge.total == expected_input_rate


def test_preflight_infers_tiers_only_from_mandatory_meters() -> None:
    """Fails when an optional default-tier meter blocks a priceable mandatory flex route."""
    card = ProviderRateCard(
        rate_card_id="test:mixed-tier-meters",
        billing_scope_id=None,
        provider="openai",
        source="test",
        source_version="test",
        currency="USD",
        effective_from=_EFFECTIVE_AT,
        entries=(
            ProviderRateEntry(
                model="openai/test-flex",
                operation="chat_completion",
                meter="input_tokens",
                unit="token",
                unit_size=Decimal(1000),
                unit_price=Decimal("0.001"),
                dimensions={"service_tier": "flex"},
            ),
            ProviderRateEntry(
                model="openai/test-flex",
                operation="chat_completion",
                meter="output_tokens",
                unit="token",
                unit_size=Decimal(1000),
                unit_price=Decimal("0.004"),
                dimensions={"service_tier": "flex"},
            ),
            ProviderRateEntry(
                model="openai/test-flex",
                operation="chat_completion",
                meter="cached_input_tokens",
                unit="token",
                unit_size=Decimal(1000),
                unit_price=Decimal("0.0001"),
                dimensions={"service_tier": "default"},
            ),
        ),
    )

    assert _preflight_provider_rate_card(
        rate_card=card,
        model="openai/test-flex",
        operation="chat_completion",
        request_dimensions={},
    ) == {"service_tier": "flex"}


def test_anthropic_schedule_distinguishes_five_minute_and_one_hour_cache_writes() -> None:
    """Fails when either published Anthropic cache-write TTL gets the wrong rate."""
    model = "anthropic/claude-sonnet-4-6"
    entries = model_spec_rate_card_entries(model=model, spec=_spec(model))
    cache_rates = {
        entry.dimensions["cache_ttl"]: entry.unit_price
        for entry in entries
        if entry.meter == "cache_write_input_tokens"
        and entry.dimensions["service_tier"] == "default"
        and entry.dimensions["long_context_tier"] == "standard"
    }

    assert cache_rates == {"5m": Decimal("0.00375"), "1h": Decimal("0.006")}


def test_bedrock_schedule_keeps_published_cache_write_without_dispatch_marker() -> None:
    """Fails when a published Bedrock rate is dropped because TTL markers are unsupported."""
    model = "bedrock/test-uncached"
    spec = replace(
        _spec("bedrock/anthropic.claude-sonnet-5-5"),
        supports_prompt_caching=False,
        supported_prompt_cache_ttls=frozenset(),
    )
    card = ProviderRateCard(
        rate_card_id=f"test:{model}",
        billing_scope_id=None,
        provider=spec.provider,
        source="test",
        source_version="test",
        currency="USD",
        effective_from=_EFFECTIVE_AT,
        entries=model_spec_rate_card_entries(model=model, spec=spec),
    )
    cache_entries = [
        entry
        for entry in card.entries
        if entry.meter == "cache_write_input_tokens"
        and entry.dimensions == {"long_context_tier": "standard", "service_tier": "default"}
    ]

    assert len(cache_entries) == 1
    assert cache_entries[0].unit_price == Decimal("0.0025")
    charge = price_provider_rate_card(
        rate_card=card,
        model=model,
        operation="chat_completion",
        request_dimensions={"long_context_tier": "standard", "service_tier": "default"},
        meter_quantities={"cache_write_input_tokens": Decimal(1000)},
    )
    assert charge.total == Decimal("0.0025")


def test_bedrock_schedule_emits_only_supported_cache_ttl_markers() -> None:
    """Fails when pricing claims a Bedrock TTL marker the model cannot dispatch."""
    base = _spec("anthropic/claude-sonnet-4-6")
    spec = replace(
        base,
        provider="bedrock",
        supports_prompt_caching=True,
        supported_prompt_cache_ttls=frozenset({"5m"}),
    )

    entries = model_spec_rate_card_entries(model="bedrock/test-cache", spec=spec)
    cache_entries = [entry for entry in entries if entry.meter == "cache_write_input_tokens"]

    assert cache_entries
    assert {entry.dimensions["cache_ttl"] for entry in cache_entries} == {"5m"}


def test_model_spec_schedule_uses_supplied_spec_and_resolves_registered_aliases() -> None:
    """Fails when schedule construction reads a global spec or keeps an alias as rate identity."""
    base = _spec("openai/gpt-5.6-luna")
    spec = replace(
        base,
        cost_per_1k_tokens={"input": "0.004", "output": "0.012", "cached": "0.001", "cache_write": None},
        service_tier_cost_per_1k_tokens={
            "batch": {"input": "0.002", "output": "0.006", "cached": "0.0005", "cache_write": None}
        },
    )

    custom_entries = model_spec_rate_card_entries(model="openai/gpt-5.6-luna", spec=spec)
    batch_input = next(
        entry
        for entry in custom_entries
        if entry.meter == "input_tokens" and entry.dimensions["service_tier"] == "batch"
    )
    alias_entries = model_spec_rate_card_entries(
        model="claude-sonnet-4-6",
        spec=_spec("claude-sonnet-4-6"),
    )

    assert batch_input.unit_price == Decimal("0.002")
    assert {entry.model for entry in alias_entries} == {"anthropic/claude-sonnet-4-6"}
