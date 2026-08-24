"""Independent fixture oracle for exact provider pricing and charges."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import pytest

from framework.billing.pricing import CostBreakdown, apply_provider_reported_total_cost, compute_cost
from framework.llm.model_registry import get_code_model_spec, set_catalog_model_specs
from tests.utils.provider_pricing_oracle import (
    PricingCase,
    PricingFixture,
    ProviderReportedCase,
    assert_cost_matches_oracle,
    calculate_expected_cost,
    load_pricing_fixture,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_FIXTURE_PATH = Path(__file__).parents[2] / "fixtures" / "provider_pricing" / "decimal_oracle_cases.json"
_PRICING_FIXTURE = load_pricing_fixture(_FIXTURE_PATH)


@pytest.fixture(scope="module")
def pricing_fixture() -> PricingFixture:
    return _PRICING_FIXTURE


@pytest.fixture(autouse=True)
def _install_oracle_catalog_override(pricing_fixture: PricingFixture):
    model_id = pricing_fixture.model_id
    code_spec = get_code_model_spec(model_id)
    set_catalog_model_specs(
        overrides={
            model_id: replace(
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
        },
        discovered={},
        snapshot_id=pricing_fixture.snapshot_id,
    )
    yield


def _production_cost(model_id: str, case: PricingCase) -> CostBreakdown:
    return compute_cost(
        model_name=model_id,
        input_tokens=case.input_tokens,
        output_tokens=case.output_tokens,
        cached_tokens=case.cached_tokens,
        cache_write_tokens=case.cache_write_tokens,
        service_tier=case.service_tier,
    )


@pytest.mark.parametrize("case", _PRICING_FIXTURE.cases, ids=lambda case: case.case_id)
def test_production_pricing_matches_independent_decimal_oracle(
    pricing_fixture: PricingFixture,
    case: PricingCase,
) -> None:
    """Fails when any base, cache, boundary, service-tier, zero, or tiny-token charge drifts."""
    expected = calculate_expected_cost(pricing_fixture, case)
    actual = _production_cost(pricing_fixture.model_id, case)

    assert_cost_matches_oracle(actual, expected)
    assert expected.rate_tier == case.expected_rate_tier
    assert expected.service_tier_pricing == case.expected_service_tier_pricing
    assert actual["pricing_version"] == pricing_fixture.snapshot_id
    assert actual["pricing_basis"]["rate_tier"] == case.expected_rate_tier
    assert actual["pricing_basis"]["service_tier_pricing"] == case.expected_service_tier_pricing
    assert actual["pricing_basis"]["billable_input_tokens"] == case.billable_input_tokens


@pytest.mark.parametrize(
    "provider_case",
    _PRICING_FIXTURE.provider_reported_cases,
    ids=lambda provider_case: provider_case.case.case_id,
)
def test_provider_reported_total_is_one_factual_receipt_line_without_invented_components(
    pricing_fixture: PricingFixture,
    provider_case: ProviderReportedCase,
) -> None:
    """Fails when a provider request total is fabricated into token-level actual costs."""
    computed_expected = calculate_expected_cost(pricing_fixture, provider_case.case)
    computed_actual = _production_cost(pricing_fixture.model_id, provider_case.case)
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


def test_provider_reported_total_rejects_binary_float() -> None:
    breakdown = _production_cost(_PRICING_FIXTURE.model_id, _PRICING_FIXTURE.cases[0])

    with pytest.raises(ValueError, match="finite non-negative USD"):
        apply_provider_reported_total_cost(
            breakdown,
            total_cost_usd=0.001,
            source="usage.cost",
        )


def _swap_input_and_output(actual: dict[str, Any]) -> None:
    actual["input_cost_usd"], actual["output_cost_usd"] = (
        actual["output_cost_usd"],
        actual["input_cost_usd"],
    )


def _change_output_rate(actual: dict[str, Any]) -> None:
    old_output = float(actual["output_cost_usd"])
    new_output = old_output * 1.5
    actual["output_cost_usd"] = new_output
    actual["total_cost_usd"] = float(actual["total_cost_usd"]) - old_output + new_output


def _omit_cache_write_component(actual: dict[str, Any]) -> None:
    del actual["cache_write_cost_usd"]


@pytest.mark.parametrize(
    ("mutation", "expected_message"),
    [
        (_swap_input_and_output, "input_cost_usd differs"),
        (_change_output_rate, "output_cost_usd differs"),
        (_omit_cache_write_component, "omitted cache_write_cost_usd"),
    ],
    ids=["swapped-rates", "changed-rate", "omitted-component"],
)
def test_oracle_rejects_pricing_mutants(
    pricing_fixture: PricingFixture,
    mutation: Callable[[dict[str, Any]], None],
    expected_message: str,
) -> None:
    """Proves plausible rate/component regressions cannot survive the oracle comparison."""
    case = next(case for case in pricing_fixture.cases if case.case_id == "one_token_per_component")
    expected = calculate_expected_cost(pricing_fixture, case)
    mutant = deepcopy(dict(_production_cost(pricing_fixture.model_id, case)))
    mutation(mutant)

    with pytest.raises(AssertionError, match=expected_message):
        assert_cost_matches_oracle(mutant, expected)
