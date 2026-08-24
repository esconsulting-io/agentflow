"""Independent Decimal oracle for provider-pricing contract tests."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import json
from pathlib import Path
from typing import Any, Mapping

RATE_BUCKETS = ("input", "output", "cached", "cache_write")
_TOKENS_PER_RATE_UNIT = Decimal(1000)
_STORAGE_QUANTUM = Decimal("0.000000000001")


@dataclass(frozen=True)
class PricingCase:
    case_id: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    service_tier: str | None
    expected_rate_tier: str
    expected_service_tier_pricing: str

    @property
    def billable_input_tokens(self) -> int:
        return self.input_tokens + self.cached_tokens + self.cache_write_tokens


@dataclass(frozen=True)
class ProviderReportedCase:
    case: PricingCase
    total_cost_usd: Decimal
    source: str
    expected_allocation: str


@dataclass(frozen=True)
class PricingFixture:
    snapshot_id: str
    model_id: str
    rates_per_1k: dict[str, Decimal]
    long_context_token_threshold: int
    long_context_rates_per_1k: dict[str, Decimal]
    service_tier_rates_per_1k: dict[str, dict[str, Decimal]]
    cases: tuple[PricingCase, ...]
    provider_reported_cases: tuple[ProviderReportedCase, ...]


@dataclass(frozen=True)
class ExpectedCost:
    input_cost_usd: Decimal
    output_cost_usd: Decimal
    cached_cost_usd: Decimal
    cache_write_cost_usd: Decimal
    total_cost_usd: Decimal
    rate_tier: str
    service_tier_pricing: str

    @property
    def components(self) -> dict[str, Decimal]:
        return {
            "input_cost_usd": self.input_cost_usd,
            "output_cost_usd": self.output_cost_usd,
            "cached_cost_usd": self.cached_cost_usd,
            "cache_write_cost_usd": self.cache_write_cost_usd,
        }


def _require_exact_decimal(value: Any, *, field_name: str) -> Decimal:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{field_name} must be an exact decimal string")
    decimal_value = Decimal(value)
    if not decimal_value.is_finite() or decimal_value < 0:
        raise ValueError(f"{field_name} must be finite and non-negative")
    return decimal_value


def _require_token_count(value: Any, *, field_name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer")
    return value


def _rate_table(value: Any, *, field_name: str) -> dict[str, Decimal]:
    if not isinstance(value, dict) or set(value) != set(RATE_BUCKETS):
        raise ValueError(f"{field_name} must contain exactly: {', '.join(RATE_BUCKETS)}")
    return {
        bucket: _require_exact_decimal(value[bucket], field_name=f"{field_name}.{bucket}") for bucket in RATE_BUCKETS
    }


def _pricing_case(value: Any) -> PricingCase:
    if not isinstance(value, dict):
        raise ValueError("Pricing cases must be objects")
    case_id = value.get("id")
    if type(case_id) is not str or not case_id or case_id != case_id.strip():
        raise ValueError("Pricing case id must be a non-empty exact string")
    service_tier = value.get("service_tier")
    if service_tier is not None and (type(service_tier) is not str or not service_tier):
        raise ValueError(f"Pricing case {case_id!r} has an invalid service tier")
    return PricingCase(
        case_id=case_id,
        input_tokens=_require_token_count(value.get("input_tokens"), field_name=f"{case_id}.input_tokens"),
        output_tokens=_require_token_count(value.get("output_tokens"), field_name=f"{case_id}.output_tokens"),
        cached_tokens=_require_token_count(value.get("cached_tokens"), field_name=f"{case_id}.cached_tokens"),
        cache_write_tokens=_require_token_count(
            value.get("cache_write_tokens"), field_name=f"{case_id}.cache_write_tokens"
        ),
        service_tier=service_tier,
        expected_rate_tier=value["expected_rate_tier"],
        expected_service_tier_pricing=value["expected_service_tier_pricing"],
    )


def load_pricing_fixture(path: Path) -> PricingFixture:
    """Load exact fixture rates without importing any production pricing code."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    model = payload["model"]
    service_tier_rates = {
        tier: _rate_table(rates, field_name=f"service_tier_rates_per_1k.{tier}")
        for tier, rates in model["service_tier_rates_per_1k"].items()
    }
    cases = tuple(_pricing_case(value) for value in payload["cases"])
    provider_reported_cases = tuple(
        ProviderReportedCase(
            case=_pricing_case(value),
            total_cost_usd=_require_exact_decimal(value["total_cost_usd"], field_name=f"{value['id']}.total_cost_usd"),
            source=value["source"],
            expected_allocation=value["expected_allocation"],
        )
        for value in payload["provider_reported_cases"]
    )
    all_case_ids = [case.case_id for case in cases] + [case.case.case_id for case in provider_reported_cases]
    if len(all_case_ids) != len(set(all_case_ids)):
        raise ValueError("Provider pricing fixture case ids must be unique")
    return PricingFixture(
        snapshot_id=payload["snapshot_id"],
        model_id=model["model_id"],
        rates_per_1k=_rate_table(model["rates_per_1k"], field_name="rates_per_1k"),
        long_context_token_threshold=model["long_context_token_threshold"],
        long_context_rates_per_1k=_rate_table(
            model["long_context_rates_per_1k"], field_name="long_context_rates_per_1k"
        ),
        service_tier_rates_per_1k=service_tier_rates,
        cases=cases,
        provider_reported_cases=provider_reported_cases,
    )


def calculate_expected_cost(fixture: PricingFixture, case: PricingCase) -> ExpectedCost:
    """Calculate expected USD components directly from exact fixture rates."""
    if case.billable_input_tokens > fixture.long_context_token_threshold:
        rates = fixture.long_context_rates_per_1k
        rate_tier = "long_context"
    else:
        rates = fixture.rates_per_1k
        rate_tier = "standard"

    service_tier_pricing = "standard"
    if case.service_tier not in {None, "default", "auto", "standard"}:
        if rate_tier != "standard":
            raise ValueError(f"Fixture does not define long-context service-tier rates for {case.service_tier!r}")
        rates = fixture.service_tier_rates_per_1k[case.service_tier]
        service_tier_pricing = "catalog_service_tier"

    components = {
        "input_cost_usd": Decimal(case.input_tokens) * rates["input"] / _TOKENS_PER_RATE_UNIT,
        "output_cost_usd": Decimal(case.output_tokens) * rates["output"] / _TOKENS_PER_RATE_UNIT,
        "cached_cost_usd": Decimal(case.cached_tokens) * rates["cached"] / _TOKENS_PER_RATE_UNIT,
        "cache_write_cost_usd": Decimal(case.cache_write_tokens) * rates["cache_write"] / _TOKENS_PER_RATE_UNIT,
    }
    return ExpectedCost(
        **components,
        total_cost_usd=sum(components.values(), Decimal(0)),
        rate_tier=rate_tier,
        service_tier_pricing=service_tier_pricing,
    )


def allocate_provider_reported_total(expected: ExpectedCost, provider_total: Decimal) -> ExpectedCost:
    """Allocate an exact provider total using the persisted proportional contract."""
    components = list(expected.components.values())
    computed_total = sum(components, Decimal(0))
    if computed_total == 0:
        allocated = [Decimal(0), provider_total, Decimal(0), Decimal(0)]
    else:
        allocated = [
            (component * provider_total / computed_total).quantize(_STORAGE_QUANTUM) for component in components
        ]
        residual = provider_total - sum(allocated, Decimal(0))
        largest_component = max(range(len(allocated)), key=allocated.__getitem__)
        allocated[largest_component] += residual
    return ExpectedCost(
        input_cost_usd=allocated[0],
        output_cost_usd=allocated[1],
        cached_cost_usd=allocated[2],
        cache_write_cost_usd=allocated[3],
        total_cost_usd=provider_total,
        rate_tier=expected.rate_tier,
        service_tier_pricing=expected.service_tier_pricing,
    )


def assert_cost_matches_oracle(actual: Mapping[str, object], expected: ExpectedCost) -> None:
    """Fail with a component-specific message when production diverges from the oracle."""
    expected_values = {**expected.components, "total_cost_usd": expected.total_cost_usd}
    for field, expected_value in expected_values.items():
        if field not in actual:
            raise AssertionError(f"Production pricing omitted {field}")
        actual_value = actual[field]
        if isinstance(actual_value, bool) or not isinstance(actual_value, (int, float, Decimal)):
            raise AssertionError(f"Production pricing returned a non-numeric {field}")
        if Decimal(str(actual_value)) != expected_value:
            raise AssertionError(
                f"Production {field} differs from Decimal oracle: actual={actual_value!r}, expected={expected_value}"
            )
