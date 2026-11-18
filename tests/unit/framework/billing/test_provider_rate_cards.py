"""Exact, immutable provider rate-card domain contracts."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, localcontext

import pytest

from framework.billing.provider_rate_cards import (
    ProviderBillingScope,
    ProviderCredentialVersion,
    ProviderRateCard,
    ProviderRateCardAmbiguityError,
    ProviderRateCardMissingEntryError,
    ProviderRateCardModelResolutionError,
    ProviderRateEntry,
    canonical_provider_rate_card_model_id,
    price_provider_rate_card,
)


def _entry(
    *,
    meter: str = "input_tokens",
    unit: str = "token",
    unit_size: Decimal = Decimal("1"),
    unit_price: Decimal = Decimal("0.000000125"),
    dimensions: dict[str, str] | None = None,
) -> ProviderRateEntry:
    return ProviderRateEntry(
        model="openai/gpt-5.4-mini",
        operation="chat_completion",
        meter=meter,
        unit=unit,
        unit_size=unit_size,
        unit_price=unit_price,
        dimensions=dimensions or {},
    )


def _card(*, entries: tuple[ProviderRateEntry, ...]) -> ProviderRateCard:
    return ProviderRateCard(
        rate_card_id="prc_openai_2026_08_22",
        billing_scope_id="pbs_platform_openai",
        provider="openai",
        source="openai_pricing",
        source_version="2026-08-22",
        currency="USD",
        effective_from=datetime(2026, 8, 22, tzinfo=timezone.utc),
        entries=entries,
    )


def test_rate_card_digest_is_exact_and_independent_of_entry_and_dimension_order() -> None:
    first = _card(
        entries=(
            _entry(dimensions={"service_tier": "standard", "reasoning_effort": "high"}),
            _entry(meter="output_tokens", unit_price=Decimal("0.000001000000000000000000000001")),
        )
    )
    second = _card(
        entries=(
            _entry(meter="output_tokens", unit_price=Decimal("0.000001000000000000000000000001")),
            _entry(dimensions={"reasoning_effort": "high", "service_tier": "standard"}),
        )
    )

    assert first.digest == second.digest
    assert len(first.digest) == 64
    assert next(entry for entry in first.entries if entry.meter == "output_tokens").unit_price == Decimal(
        "0.000001000000000000000000000001"
    )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("unit_size", 1.0, "unit_size must be a Decimal"),
        ("unit_price", 0.1, "unit_price must be a Decimal"),
        ("unit_size", Decimal("0"), "unit_size must be greater than zero"),
        ("unit_price", Decimal("-0.1"), "unit_price cannot be negative"),
    ],
)
def test_rate_entry_rejects_inexact_or_invalid_decimal_values(field: str, value: object, message: str) -> None:
    values: dict[str, object] = {
        "model": "anthropic/claude-sonnet-4-5",
        "operation": "chat_completion",
        "meter": "input_tokens",
        "unit": "token",
        "unit_size": Decimal("1"),
        "unit_price": Decimal("0.000003"),
        "dimensions": {},
    }
    values[field] = value

    with pytest.raises((TypeError, ValueError), match=message):
        ProviderRateEntry(**values)  # type: ignore[arg-type]


def test_rate_card_rejects_ambiguous_or_mutable_contracts() -> None:
    duplicate = _entry()

    with pytest.raises(ValueError, match="duplicate semantic entries"):
        _card(entries=(duplicate, duplicate))
    with pytest.raises(ValueError, match="at least one entry"):
        _card(entries=())
    with pytest.raises(ValueError, match="timezone-aware"):
        ProviderRateCard(
            rate_card_id="prc_naive",
            billing_scope_id=None,
            provider="openai",
            source="openai_pricing",
            source_version="2026-08-22",
            currency="USD",
            effective_from=datetime(2026, 8, 22),
            entries=(duplicate,),
        )
    with pytest.raises(ValueError, match="USD"):
        ProviderRateCard(
            rate_card_id="prc_eur",
            billing_scope_id=None,
            provider="openai",
            source="openai_pricing",
            source_version="2026-08-22",
            currency="EUR",
            effective_from=datetime(2026, 8, 22, tzinfo=timezone.utc),
            entries=(duplicate,),
        )

    with pytest.raises(ValueError, match="provider must be lowercase"):
        ProviderRateCard(
            rate_card_id="prc_upper_provider",
            billing_scope_id=None,
            provider="OpenAI",
            source="openai_pricing",
            source_version="2026-08-22",
            currency="USD",
            effective_from=datetime(2026, 8, 22, tzinfo=timezone.utc),
            entries=(duplicate,),
        )

    unqualified = ProviderRateEntry(
        model="gpt-5.4-mini",
        operation="chat_completion",
        meter="input_tokens",
        unit="token",
        unit_size=Decimal("1"),
        unit_price=Decimal("0.000000125"),
    )
    with pytest.raises(ValueError, match="openai.*qualified model ids"):
        _card(entries=(unqualified,))

    with pytest.raises(TypeError):
        duplicate.dimensions["reasoning_effort"] = "low"  # type: ignore[index]


def test_google_rate_card_accepts_canonical_gemini_model_namespace() -> None:
    card = ProviderRateCard(
        rate_card_id="prc_google",
        billing_scope_id=None,
        provider="google",
        source="google_pricing",
        source_version="2026-08-22",
        currency="USD",
        effective_from=datetime(2026, 8, 22, tzinfo=timezone.utc),
        entries=(
            ProviderRateEntry(
                model="gemini/gemini-3.5-flash-lite",
                operation="chat_completion",
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1000000"),
                unit_price=Decimal("0.30"),
            ),
        ),
    )

    assert card.provider == "google"


@pytest.mark.parametrize(
    ("provider", "canonical_model"),
    [
        ("openai", "openai/catalog-only-runtime-model"),
        ("google", "gemini/catalog-only-runtime-model"),
    ],
)
def test_rate_card_resolves_unique_catalog_only_bare_model(
    provider: str,
    canonical_model: str,
) -> None:
    card = ProviderRateCard(
        rate_card_id=f"prc_{provider}_catalog_only",
        billing_scope_id=None,
        provider=provider,
        source=f"{provider}_pricing",
        source_version="2026-08-23",
        currency="USD",
        effective_from=datetime(2026, 8, 23, tzinfo=timezone.utc),
        entries=(
            ProviderRateEntry(
                model=canonical_model,
                operation="chat_completion",
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1"),
                unit_price=Decimal("0.000001"),
            ),
        ),
    )

    assert (
        canonical_provider_rate_card_model_id(
            rate_card=card,
            model="catalog-only-runtime-model",
            operation="chat_completion",
        )
        == canonical_model
    )
    charge = price_provider_rate_card(
        rate_card=card,
        model="catalog-only-runtime-model",
        operation="chat_completion",
        request_dimensions={},
        meter_quantities={"input_tokens": Decimal("10")},
    )
    assert charge.total == Decimal("0.000010")


def test_rate_card_model_resolution_fails_closed_for_unknown_and_ambiguous_variants() -> None:
    card = _card(
        entries=(
            _entry(),
            ProviderRateEntry(
                model="openai/gpt-5.4-mini-2026-03-17",
                operation="chat_completion",
                meter="input_tokens",
                unit="token",
                unit_size=Decimal("1"),
                unit_price=Decimal("0.000000125"),
            ),
        )
    )

    with pytest.raises(ProviderRateCardModelResolutionError, match="unknown model"):
        canonical_provider_rate_card_model_id(
            rate_card=card,
            model="catalog-only-runtime-model-unknown",
            operation="chat_completion",
        )
    with pytest.raises(ProviderRateCardModelResolutionError, match="ambiguous model"):
        canonical_provider_rate_card_model_id(
            rate_card=card,
            model="gpt-5.4-mini-2026-03-17",
            operation="chat_completion",
        )


def test_billing_identity_domain_accepts_only_non_secret_stable_identifiers() -> None:
    scope = ProviderBillingScope(
        billing_scope_id="pbs_platform_openai",
        provider="openai",
        scope_kind="platform",
        pricing_authorization="standard_list",
    )
    version = ProviderCredentialVersion(
        credential_version_id="pcv_openai_2026_08_22",
        billing_scope_id=scope.billing_scope_id,
    )

    assert scope.scope_kind == "platform"
    assert scope.pricing_authorization == "standard_list"
    assert version.billing_scope_id == scope.billing_scope_id
    assert set(scope.to_record()) == {"billing_scope_id", "provider", "scope_kind", "pricing_authorization"}
    assert set(version.to_record()) == {"credential_version_id", "billing_scope_id"}

    with pytest.raises(ValueError, match="platform or byo"):
        ProviderBillingScope(
            billing_scope_id="pbs_invalid",
            provider="openai",
            scope_kind="global",
            pricing_authorization="scope_bound",
        )

    with pytest.raises(TypeError, match="pricing_authorization"):
        ProviderBillingScope(
            billing_scope_id="pbs_byo_implicit",
            provider="openai",
            scope_kind="byo",
        )

    for authorization in ("standard_list", "scope_bound"):
        assert (
            ProviderBillingScope(
                billing_scope_id=f"pbs_byo_{authorization}",
                provider="openai",
                scope_kind="byo",
                pricing_authorization=authorization,
            ).pricing_authorization
            == authorization
        )

    with pytest.raises(ValueError, match="provider must be lowercase"):
        ProviderBillingScope(
            billing_scope_id="pbs_platform_openai",
            provider="OpenAI",
            scope_kind="platform",
            pricing_authorization="standard_list",
        )


def test_rate_entry_rejects_noncanonical_operation() -> None:
    with pytest.raises(ValueError, match="operation must be one of"):
        ProviderRateEntry(
            model="openai/gpt-5.4-mini",
            operation="chat.completions",
            meter="input_tokens",
            unit="token",
            unit_size=Decimal("1"),
            unit_price=Decimal("0.000000125"),
        )


def test_runtime_pricing_selects_the_most_specific_service_tier() -> None:
    default = _entry(unit_price=Decimal("0.000001"))
    priority = _entry(
        unit_price=Decimal("0.000003"),
        dimensions={"service_tier": "priority"},
    )
    charge = price_provider_rate_card(
        rate_card=_card(entries=(default, priority)),
        model="openai/gpt-5.4-mini",
        operation="chat_completion",
        request_dimensions={"service_tier": "priority"},
        meter_quantities={"input_tokens": Decimal("1000")},
    )

    assert charge.source == "rate_card"
    assert charge.source_reference == "prc_openai_2026_08_22"
    assert charge.total == Decimal("0.003")
    assert charge.lines[0].rate_entry_id == priority.digest
    assert charge.lines[0].dimensions == {"service_tier": "priority"}

    standard_charge = price_provider_rate_card(
        rate_card=_card(entries=(default, priority)),
        model="openai/gpt-5.4-mini",
        operation="chat_completion",
        request_dimensions={"service_tier": "standard"},
        meter_quantities={"input_tokens": Decimal("1000")},
    )
    assert standard_charge.total == Decimal("0.001")
    assert standard_charge.lines[0].rate_entry_id == default.digest


def test_runtime_pricing_matches_region_and_long_context_as_an_exact_subset() -> None:
    region_only = _entry(
        meter="output_tokens",
        unit_size=Decimal("1000000"),
        unit_price=Decimal("10"),
        dimensions={"region": "us-east-1"},
    )
    long_context_region = _entry(
        meter="output_tokens",
        unit_size=Decimal("1000000"),
        unit_price=Decimal("14"),
        dimensions={"long_context": "true", "region": "us-east-1"},
    )
    charge = price_provider_rate_card(
        rate_card=_card(entries=(region_only, long_context_region)),
        model="openai/gpt-5.4-mini",
        operation="chat_completion",
        request_dimensions={
            "long_context": "true",
            "region": "us-east-1",
            "service_tier": "standard",
        },
        meter_quantities={"output_tokens": Decimal("2000000")},
    )

    assert charge.total == Decimal("28")
    assert charge.lines[0].rate_entry_id == long_context_region.digest


def test_runtime_pricing_supports_arbitrary_generic_request_meters() -> None:
    request = _entry(
        meter="requests",
        unit="request",
        unit_price=Decimal("0.02"),
    )
    search = _entry(
        meter="search_queries",
        unit="query",
        unit_price=Decimal("0.005"),
    )
    charge = price_provider_rate_card(
        rate_card=_card(entries=(request, search)),
        model="openai/gpt-5.4-mini",
        operation="chat_completion",
        request_dimensions={},
        meter_quantities={
            "requests": Decimal("3"),
            "search_queries": Decimal("7"),
        },
    )

    assert {line.meter for line in charge.lines} == {"requests", "search_queries"}
    assert charge.total == Decimal("0.095")


def test_runtime_pricing_rejects_equally_specific_matching_entries() -> None:
    region = _entry(
        unit_price=Decimal("0.000001"),
        dimensions={"region": "us-east-1"},
    )
    priority = _entry(
        unit_price=Decimal("0.000002"),
        dimensions={"service_tier": "priority"},
    )

    with pytest.raises(ProviderRateCardAmbiguityError, match="input_tokens.*equally specific"):
        price_provider_rate_card(
            rate_card=_card(entries=(region, priority)),
            model="openai/gpt-5.4-mini",
            operation="chat_completion",
            request_dimensions={"region": "us-east-1", "service_tier": "priority"},
            meter_quantities={"input_tokens": Decimal("1")},
        )


def test_runtime_pricing_fails_closed_when_a_nonzero_meter_has_no_entry() -> None:
    with pytest.raises(ProviderRateCardMissingEntryError, match="output_tokens"):
        price_provider_rate_card(
            rate_card=_card(entries=(_entry(),)),
            model="openai/gpt-5.4-mini",
            operation="chat_completion",
            request_dimensions={},
            meter_quantities={
                "input_tokens": Decimal("1"),
                "output_tokens": Decimal("1"),
            },
        )


def test_runtime_pricing_preserves_decimal_exactness_independent_of_context() -> None:
    precise = _entry(
        unit_size=Decimal("1000000"),
        unit_price=Decimal("0.12345678901234567890123456789"),
    )

    with localcontext() as context:
        context.prec = 6
        charge = price_provider_rate_card(
            rate_card=_card(entries=(precise,)),
            model="openai/gpt-5.4-mini",
            operation="chat_completion",
            request_dimensions={},
            meter_quantities={"input_tokens": Decimal("3")},
        )

    assert charge.total == Decimal("0.00000037037036703703703670370370367")


def test_runtime_pricing_rejects_float_meter_quantities() -> None:
    with pytest.raises(TypeError, match=r"meter_quantities\['input_tokens'\] must be a Decimal"):
        price_provider_rate_card(
            rate_card=_card(entries=(_entry(),)),
            model="openai/gpt-5.4-mini",
            operation="chat_completion",
            request_dimensions={},
            meter_quantities={"input_tokens": 1.0},  # type: ignore[dict-item]
        )


def test_runtime_pricing_omits_unpriced_zero_meters_when_charge_remains_valid() -> None:
    charge = price_provider_rate_card(
        rate_card=_card(entries=(_entry(),)),
        model="openai/gpt-5.4-mini",
        operation="chat_completion",
        request_dimensions={},
        meter_quantities={
            "input_tokens": Decimal("10"),
            "output_tokens": Decimal("0"),
        },
    )

    assert [line.meter for line in charge.lines] == ["input_tokens"]


def test_runtime_pricing_retains_one_factual_line_for_an_all_zero_charge() -> None:
    charge = price_provider_rate_card(
        rate_card=_card(entries=(_entry(),)),
        model="openai/gpt-5.4-mini",
        operation="chat_completion",
        request_dimensions={},
        meter_quantities={
            "input_tokens": Decimal("0"),
            "output_tokens": Decimal("0"),
        },
    )

    assert charge.total == Decimal("0")
    assert len(charge.lines) == 1
    assert charge.lines[0].meter == "input_tokens"
