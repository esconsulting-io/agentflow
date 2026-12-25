"""Independent fixture oracle for exact provider pricing and charges."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agentflow_core.llm.billing.code_pricing import code_catalog_rate_card
from agentflow_core.llm.billing.model_spec_pricing import model_spec_rate_card_entries
from agentflow_core.llm.billing.pricing import CostBreakdown, apply_provider_reported_total_cost
from agentflow_core.llm.billing.provider_charge_plan import ProviderChargePlan
from agentflow_core.llm.billing.provider_usage_pricing import cost_breakdown_for_exact_model
from agentflow_core.llm.model_registry import get_code_model_spec
from tests.utils.provider_pricing_oracle import (
    PricingCase,
    PricingFixture,
    ProviderReportedCase,
    assert_cost_matches_oracle,
    calculate_expected_cost,
    load_pricing_fixture,
)

_FIXTURE_PATH = Path(__file__).parents[2] / "fixtures" / "provider_pricing" / "decimal_oracle_cases.json"
_PRICING_FIXTURE = load_pricing_fixture(_FIXTURE_PATH)


@pytest.fixture(scope="module")
def pricing_fixture() -> PricingFixture:
    return _PRICING_FIXTURE


@pytest.fixture(scope="module")
def oracle_plan(pricing_fixture: PricingFixture) -> ProviderChargePlan:
    model_id = pricing_fixture.model_id
    code_spec = get_code_model_spec(model_id)
    spec = replace(
        code_spec,
        cost_per_1k_tokens={key: float(value) for key, value in pricing_fixture.rates_per_1k.items()},
        long_context_token_threshold=pricing_fixture.long_context_token_threshold,
        long_context_cost_per_1k_tokens={
            key: float(value) for key, value in pricing_fixture.long_context_rates_per_1k.items()
        },
        service_tier_cost_per_1k_tokens={
            tier: {key: float(value) for key, value in rates.items()}
            for tier, rates in pricing_fixture.service_tier_rates_per_1k.items()
        },
        long_context_service_tier_cost_per_1k_tokens=None,
    )
    card = replace(
        code_catalog_rate_card(model=model_id, provider="openai"),
        entries=model_spec_rate_card_entries(model=model_id, spec=spec),
    )
    return ProviderChargePlan(
        installation_id=None,
        billing_scope_id="fixture",
        credential_version_id="fixture",
        provider="openai",
        operation="chat_completion",
        effective_at=datetime.now(timezone.utc),
        request_dimensions={},
        rate_card=card,
    )


def _production_cost(model_id: str, case: PricingCase, plan: ProviderChargePlan) -> CostBreakdown:
    breakdown, _ = cost_breakdown_for_exact_model(
        requested_model_name=model_id,
        charge_plan=plan,
        model_name=model_id,
        input_tokens=case.input_tokens,
        output_tokens=case.output_tokens,
        cached_tokens=case.cached_tokens,
        cache_write_tokens=case.cache_write_tokens,
        service_tier=case.service_tier,
    )
    assert breakdown is not None
    return breakdown


@pytest.mark.parametrize("case", _PRICING_FIXTURE.cases, ids=lambda case: case.case_id)
def test_production_pricing_matches_independent_decimal_oracle(
    pricing_fixture: PricingFixture,
    oracle_plan: ProviderChargePlan,
    case: PricingCase,
) -> None:
    """Fails when any base, cache, boundary, service-tier, zero, or tiny-token charge drifts."""
    expected = calculate_expected_cost(pricing_fixture, case)
    actual = _production_cost(pricing_fixture.model_id, case, oracle_plan)

    assert_cost_matches_oracle(actual, expected)
    assert expected.rate_tier == case.expected_rate_tier
    assert expected.service_tier_pricing == case.expected_service_tier_pricing
    assert actual["execution_charge"].total == expected.total_cost_usd
    assert actual["pricing_basis"]["rate_card_id"] == oracle_plan.rate_card_id


@pytest.mark.parametrize(
    "provider_case",
    _PRICING_FIXTURE.provider_reported_cases,
    ids=lambda provider_case: provider_case.case.case_id,
)
def test_provider_reported_total_is_one_factual_receipt_line_without_invented_components(
    pricing_fixture: PricingFixture,
    oracle_plan: ProviderChargePlan,
    provider_case: ProviderReportedCase,
) -> None:
    """Fails when a provider request total is fabricated into token-level actual costs."""
    computed_expected = calculate_expected_cost(pricing_fixture, provider_case.case)
    computed_actual = _production_cost(pricing_fixture.model_id, provider_case.case, oracle_plan)
    assert_cost_matches_oracle(computed_actual, computed_expected)

    actual = apply_provider_reported_total_cost(
        deepcopy(computed_actual),
        total_cost_usd=provider_case.total_cost_usd,
        source=provider_case.source,
    )

    for field in ("input_cost_usd", "output_cost_usd", "cached_cost_usd", "cache_write_cost_usd"):
        assert actual[field] == 0
    assert actual["total_cost_usd"] == provider_case.total_cost_usd
    assert actual["pricing_basis"]["pricing_source"] == computed_actual["pricing_basis"]["pricing_source"]
    assert actual["pricing_basis"]["cost_source"] == "provider_reported_total"
    assert actual["pricing_basis"]["provider_reported_cost_source"] == provider_case.source
    charge = actual["execution_charge"]
    assert charge.source == "provider_receipt"
    assert charge.source_reference == provider_case.source
    assert charge.total == provider_case.total_cost_usd
    assert len(charge.lines) == 1
    assert charge.lines[0].meter == "provider_request_total"
    assert charge.lines[0].amount == provider_case.total_cost_usd


def test_provider_reported_total_rejects_binary_float(oracle_plan: ProviderChargePlan) -> None:
    breakdown = _production_cost(_PRICING_FIXTURE.model_id, _PRICING_FIXTURE.cases[0], oracle_plan)

    with pytest.raises(ValueError, match="finite non-negative USD"):
        apply_provider_reported_total_cost(
            breakdown,
            total_cost_usd=0.001,
            source="usage.cost",
        )
