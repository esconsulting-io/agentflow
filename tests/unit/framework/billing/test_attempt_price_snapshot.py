from datetime import datetime, timezone
from decimal import Decimal

import pytest

from agentflow_core.llm.billing.attempt_price_snapshot import snapshot_provider_rate_card
from agentflow_core.llm.billing.provider_rate_cards import (
    ProviderRateCard,
    ProviderRateEntry,
)
from agentflow_core.usage_contracts.attempt_price_snapshot import AttemptPriceRate, AttemptPriceSnapshot
from agentflow_core.usage_contracts.canonical_json import canonical_json_digest


@pytest.mark.parametrize("base_model", ["anthropic.claude-sonnet-4-6", "anthropic.claude-haiku-4-5-20251001-v1:0"])
@pytest.mark.parametrize(
    ("prefix", "route", "price"), [("us.", "geo", "3"), ("global.", "global", "2"), ("", "in_region", "4")]
)
def test_bedrock_snapshot_uses_base_rate_key_but_retains_dispatch_profile(base_model, prefix, route, price):
    card = ProviderRateCard(
        rate_card_id="bedrock-scoped-card",
        billing_scope_id="fabrikam-scope",
        provider="bedrock",
        source="aws-price-list",
        source_version="2026-09-01",
        currency="USD",
        effective_from=datetime(2026, 9, 1, tzinfo=timezone.utc),
        entries=tuple(
            ProviderRateEntry(
                model=f"bedrock/{base_model}",
                operation="chat_completion",
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal(amount),
                dimensions={"source_region": "us-east-1", "routing_type": routing},
            )
            for routing, amount in [("geo", "3"), ("global", "2"), ("in_region", "4")]
        ),
    )
    dispatch_model = f"bedrock/{prefix}{base_model}"
    snapshot = snapshot_provider_rate_card(
        rate_card=card,
        model_name=dispatch_model,
        operation="chat_completion",
        request_dimensions={"source_region": "us-east-1", "routing_type": route},
        ceiling_usd=Decimal("1"),
        conservative=False,
    )
    assert snapshot.model_name == dispatch_model
    assert snapshot.source_digest == card.digest
    assert len(snapshot.rates) == 1
    assert snapshot.rates[0].unit_price == Decimal(price)
    assert snapshot.rates[0].dimensions["routing_type"] == route
    assert AttemptPriceSnapshot.from_payload(snapshot.to_payload()) == snapshot


def _snapshot() -> AttemptPriceSnapshot:
    return AttemptPriceSnapshot(
        provider="anthropic",
        model_name="anthropic/claude-sonnet-4-5",
        operation="chat_completion",
        currency="USD",
        pricing_source="anthropic-pricing",
        source_reference="rate-card-test",
        source_version="2026-09-01",
        source_effective_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        source_digest="a" * 64,
        request_dimensions={
            "service_tier": "default",
            "long_context_tier": "standard",
            "routing_mode": "direct",
            "batch_mode": "synchronous",
        },
        rates=(
            AttemptPriceRate(
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("3"),
                rate_entry_id="rate-input",
                dimensions={"service_tier": "default", "long_context_tier": "standard"},
            ),
            AttemptPriceRate(
                meter="output_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("15"),
                rate_entry_id="rate-output",
                dimensions={"service_tier": "default", "long_context_tier": "standard"},
            ),
            AttemptPriceRate(
                meter="cached_input_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("0.30"),
                rate_entry_id="rate-cache-read",
                dimensions={"service_tier": "default", "long_context_tier": "standard"},
            ),
            AttemptPriceRate(
                meter="cache_write_input_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("6"),
                rate_entry_id="rate-cache-write-1h",
                dimensions={
                    "cache_ttl": "1h",
                    "service_tier": "default",
                    "long_context_tier": "standard",
                },
            ),
        ),
        conservative=True,
        ceiling_usd=Decimal("0.42"),
    )


def test_snapshot_round_trip_preserves_every_selected_price_dimension() -> None:
    snapshot = _snapshot()

    restored = AttemptPriceSnapshot.from_payload(snapshot.to_payload())

    assert restored == snapshot
    assert restored.digest == snapshot.digest
    assert restored.ceiling_usd == Decimal("0.42")
    assert {rate.meter for rate in restored.rates} == {
        "input_tokens",
        "output_tokens",
        "cached_input_tokens",
        "cache_write_input_tokens",
    }
    cache_write = next(rate for rate in restored.rates if rate.meter == "cache_write_input_tokens")
    assert cache_write.rate_entry_id == "rate-cache-write-1h"
    assert cache_write.dimensions["cache_ttl"] == "1h"
    assert restored.request_dimensions == {
        "batch_mode": "synchronous",
        "long_context_tier": "standard",
        "routing_mode": "direct",
        "service_tier": "default",
    }


def test_snapshot_digest_rejects_a_repriced_payload() -> None:
    payload = _snapshot().to_payload()
    payload["rates"][0]["unit_price"] = "999"

    with pytest.raises(ValueError, match="digest"):
        AttemptPriceSnapshot.from_payload(payload)


def test_snapshot_requires_an_exact_finite_ceiling() -> None:
    with pytest.raises(ValueError, match="ceiling_usd"):
        AttemptPriceSnapshot.from_payload({**_snapshot().to_payload(), "ceiling_usd": "Infinity"})


def test_snapshot_allows_a_zero_cost_attempt_ceiling() -> None:
    payload = {**_snapshot().to_payload(), "ceiling_usd": "0"}
    payload.pop("digest")
    snapshot = AttemptPriceSnapshot.from_payload({**payload, "digest": canonical_json_digest(payload)})

    assert snapshot.ceiling_usd == Decimal(0)


@pytest.mark.parametrize(
    ("field_name", "value", "message"),
    (
        ("ceiling_usd", "0.420", "canonical decimal"),
        ("ceiling_usd", 0.42, "canonical decimal"),
        ("source_effective_at", "2026-09-01 00:00:00+00:00", "canonical UTC"),
    ),
)
def test_snapshot_wire_payload_rejects_noncanonical_values(field_name: str, value: object, message: str) -> None:
    payload = _snapshot().to_payload()
    payload[field_name] = value

    with pytest.raises(ValueError, match=message):
        AttemptPriceSnapshot.from_payload(payload)


def test_rate_card_snapshot_copies_only_prices_applicable_to_the_request() -> None:
    card = ProviderRateCard(
        rate_card_id="rate-card-1",
        billing_scope_id="scope-1",
        provider="openai",
        source="repository-catalog",
        source_version="2026-09-01",
        currency="USD",
        effective_from=datetime(2026, 9, 1, tzinfo=timezone.utc),
        entries=tuple(
            ProviderRateEntry(
                model="openai/gpt-5.4-mini",
                operation="chat_completion",
                meter=meter,
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=price,
                dimensions={"service_tier": tier, "long_context_tier": "standard"},
            )
            for tier, meter, price in (
                ("default", "input_tokens", Decimal("0.25")),
                ("default", "output_tokens", Decimal("2")),
                ("priority", "input_tokens", Decimal("0.50")),
                ("priority", "output_tokens", Decimal("4")),
            )
        ),
    )

    snapshot = snapshot_provider_rate_card(
        rate_card=card,
        model_name="openai/gpt-5.4-mini",
        operation="chat_completion",
        request_dimensions={
            "service_tier": "default",
            "long_context_tier": "standard",
            "routing_mode": "direct",
        },
        ceiling_usd=Decimal("0.01"),
        conservative=True,
    )

    assert {rate.unit_price for rate in snapshot.rates} == {Decimal("0.25"), Decimal("2")}
    assert snapshot.source_digest == card.digest
    assert snapshot.request_dimensions["routing_mode"] == "direct"
    assert {rate.rate_entry_id for rate in snapshot.rates} == {
        entry.digest for entry in card.entries if entry.dimensions["service_tier"] == "default"
    }


def test_rate_card_snapshot_selects_the_most_specific_rate_per_meter() -> None:
    common = {
        "model": "openai/gpt-5.4-mini",
        "operation": "chat_completion",
        "meter": "input_tokens",
        "unit": "token",
        "unit_size": Decimal("1000000"),
    }
    card = ProviderRateCard(
        rate_card_id="rate-card-specificity",
        billing_scope_id="scope-1",
        provider="openai",
        source="repository-catalog",
        source_version="2026-09-01",
        currency="USD",
        effective_from=datetime(2026, 9, 1, tzinfo=timezone.utc),
        entries=(
            ProviderRateEntry(**common, unit_price=Decimal("1")),
            ProviderRateEntry(
                **common,
                unit_price=Decimal("2"),
                dimensions={"service_tier": "priority"},
            ),
        ),
    )

    snapshot = snapshot_provider_rate_card(
        rate_card=card,
        model_name="openai/gpt-5.4-mini",
        operation="chat_completion",
        request_dimensions={"service_tier": "priority"},
        ceiling_usd=Decimal("0.01"),
        conservative=True,
    )

    assert len(snapshot.rates) == 1
    assert snapshot.rates[0].unit_price == Decimal("2")


def test_rate_card_snapshot_captures_all_unresolved_long_context_and_cache_ttl_variants() -> None:
    entries: list[ProviderRateEntry] = []
    for long_context_tier, input_price, output_price in (
        ("standard", Decimal("3"), Decimal("15")),
        ("above_200000_tokens", Decimal("6"), Decimal("22.5")),
    ):
        for meter, price in (("input_tokens", input_price), ("output_tokens", output_price)):
            entries.append(
                ProviderRateEntry(
                    model="anthropic/claude-sonnet-4-5",
                    operation="chat_completion",
                    meter=meter,
                    unit="token",
                    unit_size=Decimal("1000000"),
                    unit_price=price,
                    dimensions={"service_tier": "default", "long_context_tier": long_context_tier},
                )
            )
        for cache_ttl, price in (("5m", input_price * Decimal("1.25")), ("1h", input_price * Decimal("2"))):
            entries.append(
                ProviderRateEntry(
                    model="anthropic/claude-sonnet-4-5",
                    operation="chat_completion",
                    meter="cache_write_input_tokens",
                    unit="token",
                    unit_size=Decimal("1000000"),
                    unit_price=price,
                    dimensions={
                        "service_tier": "default",
                        "long_context_tier": long_context_tier,
                        "cache_ttl": cache_ttl,
                    },
                )
            )
    entries.append(
        ProviderRateEntry(
            model="anthropic/claude-sonnet-4-5",
            operation="chat_completion",
            meter="input_tokens",
            unit="token",
            unit_size=Decimal("1000000"),
            unit_price=Decimal("99"),
            dimensions={"service_tier": "priority", "long_context_tier": "standard"},
        )
    )
    card = ProviderRateCard(
        rate_card_id="anthropic-repository-card",
        billing_scope_id="scope-1",
        provider="anthropic",
        source="repository-catalog",
        source_version="2026-09-01",
        currency="USD",
        effective_from=datetime(2026, 9, 1, tzinfo=timezone.utc),
        entries=tuple(entries),
    )

    snapshot = snapshot_provider_rate_card(
        rate_card=card,
        model_name="anthropic/claude-sonnet-4-5",
        operation="chat_completion",
        request_dimensions={"service_tier": "default"},
        ceiling_usd=Decimal("10"),
        conservative=True,
    )

    assert len(snapshot.rates) == 8
    assert {
        (rate.meter, rate.dimensions["long_context_tier"], rate.dimensions.get("cache_ttl")) for rate in snapshot.rates
    } == {
        ("input_tokens", "standard", None),
        ("input_tokens", "above_200000_tokens", None),
        ("output_tokens", "standard", None),
        ("output_tokens", "above_200000_tokens", None),
        ("cache_write_input_tokens", "standard", "5m"),
        ("cache_write_input_tokens", "standard", "1h"),
        ("cache_write_input_tokens", "above_200000_tokens", "5m"),
        ("cache_write_input_tokens", "above_200000_tokens", "1h"),
    }


def test_rate_card_snapshot_keeps_most_specific_rate_when_dynamic_dimensions_are_resolved() -> None:
    common = {
        "model": "anthropic/claude-sonnet-4-5",
        "operation": "chat_completion",
        "meter": "input_tokens",
        "unit": "token",
        "unit_size": Decimal("1000000"),
    }
    card = ProviderRateCard(
        rate_card_id="anthropic-resolved-card",
        billing_scope_id="scope-1",
        provider="anthropic",
        source="repository-catalog",
        source_version="2026-09-01",
        currency="USD",
        effective_from=datetime(2026, 9, 1, tzinfo=timezone.utc),
        entries=(
            ProviderRateEntry(**common, unit_price=Decimal("1")),
            ProviderRateEntry(
                **common,
                unit_price=Decimal("3"),
                dimensions={"service_tier": "default", "long_context_tier": "standard"},
            ),
            ProviderRateEntry(
                **common,
                unit_price=Decimal("6"),
                dimensions={"service_tier": "default", "long_context_tier": "above_200000_tokens"},
            ),
        ),
    )

    snapshot = snapshot_provider_rate_card(
        rate_card=card,
        model_name="anthropic/claude-sonnet-4-5",
        operation="chat_completion",
        request_dimensions={"service_tier": "default", "long_context_tier": "standard"},
        ceiling_usd=Decimal("10"),
        conservative=True,
    )

    assert len(snapshot.rates) == 1
    assert snapshot.rates[0].unit_price == Decimal("3")


def test_rate_card_snapshot_rejects_when_no_price_is_applicable() -> None:
    card = ProviderRateCard(
        rate_card_id="rate-card-required-dimension",
        billing_scope_id="scope-1",
        provider="openai",
        source="repository-catalog",
        source_version="2026-09-01",
        currency="USD",
        effective_from=datetime(2026, 9, 1, tzinfo=timezone.utc),
        entries=(
            ProviderRateEntry(
                model="openai/gpt-5.4-mini",
                operation="chat_completion",
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("2"),
                dimensions={"service_tier": "priority"},
            ),
        ),
    )

    with pytest.raises(ValueError, match="no prices applicable"):
        snapshot_provider_rate_card(
            rate_card=card,
            model_name="openai/gpt-5.4-mini",
            operation="chat_completion",
            request_dimensions={},
            ceiling_usd=Decimal("0.01"),
            conservative=True,
        )


def test_rate_card_snapshot_ignores_an_inapplicable_optional_meter() -> None:
    card = ProviderRateCard(
        rate_card_id="rate-card-optional-route",
        billing_scope_id="scope-1",
        provider="openai",
        source="repository-catalog",
        source_version="2026-09-01",
        currency="USD",
        effective_from=datetime(2026, 9, 1, tzinfo=timezone.utc),
        entries=(
            ProviderRateEntry(
                model="openai/gpt-5.4-mini",
                operation="chat_completion",
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("2"),
            ),
            ProviderRateEntry(
                model="openai/gpt-5.4-mini",
                operation="chat_completion",
                meter="cached_input_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("0.5"),
                dimensions={"route": "regional"},
            ),
        ),
    )

    snapshot = snapshot_provider_rate_card(
        rate_card=card,
        model_name="openai/gpt-5.4-mini",
        operation="chat_completion",
        request_dimensions={},
        ceiling_usd=Decimal("0.01"),
        conservative=True,
    )

    assert [rate.meter for rate in snapshot.rates] == ["input_tokens"]
