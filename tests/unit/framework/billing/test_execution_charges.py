"""Behavioral contract tests for exact AgentFlow execution charges."""

from decimal import Decimal

import pytest

from framework.billing.execution_charges import BillableLineItem, ExecutionCharge

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _input_line(**overrides: object) -> BillableLineItem:
    values: dict[str, object] = {
        "meter": "input_tokens",
        "quantity": Decimal("1250"),
        "unit": "token",
        "unit_size": Decimal("1000"),
        "unit_price": Decimal("0.003"),
        "amount": Decimal("0.00375"),
        "rate_entry_id": "rate-entry-input",
        "dimensions": {"model": "anthropic/claude-sonnet", "service_tier": "default"},
    }
    values.update(overrides)
    return BillableLineItem(**values)


def test_execution_charge_preserves_generic_exact_line_items() -> None:
    """Fails when a valid non-token SKU cannot participate in one exact charge."""
    input_line = _input_line()
    search_line = BillableLineItem(
        meter="web_search_requests",
        quantity=Decimal("2"),
        unit="request",
        unit_size=Decimal("1"),
        unit_price=Decimal("0.01"),
        amount=Decimal("0.02"),
        rate_entry_id="rate-entry-search",
        dimensions={"search_context_size": "medium"},
    )

    charge = ExecutionCharge(
        source="rate_card",
        source_reference="rate-card-2026-08-22",
        currency="USD",
        lines=(input_line, search_line),
        total=Decimal("0.02375"),
    )

    assert charge.total == Decimal("0.02375")
    assert charge.total_cost_usd == Decimal("0.02375")
    assert charge.lines == (input_line, search_line)
    assert charge.to_payload()["lines"][1] == {
        "meter": "web_search_requests",
        "quantity": "2",
        "unit": "request",
        "unit_size": "1",
        "unit_price": "0.01",
        "amount": "0.02",
        "rate_entry_id": "rate-entry-search",
        "dimensions": {"search_context_size": "medium"},
    }


@pytest.mark.parametrize("field", ["quantity", "unit_size", "unit_price", "amount"])
def test_billable_line_rejects_binary_float_amounts(field: str) -> None:
    """Fails when binary floating-point values can enter the exact charge domain."""
    with pytest.raises(TypeError, match=f"{field} must be a Decimal"):
        _input_line(**{field: 0.1})


def test_billable_line_rejects_an_amount_that_does_not_match_its_rate() -> None:
    """Fails when quantity, unit price, and amount can contradict each other."""
    with pytest.raises(ValueError, match=r"amount must exactly equal quantity \* unit_price / unit_size"):
        _input_line(amount=Decimal("0.00374"))


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"total": Decimal("0.00374")}, "total must exactly equal the sum of line amounts"),
        ({"total": Decimal("NaN")}, "total must be finite and non-negative"),
        ({"currency": "EUR"}, "currency must be exactly 'USD'"),
        ({"source": "estimated"}, "source must be one of"),
        ({"lines": ()}, "lines must contain at least one billable line item"),
    ],
)
def test_execution_charge_rejects_inexact_or_unsupported_contracts(
    overrides: dict[str, object],
    message: str,
) -> None:
    """Fails when a charge can claim an unsupported source/currency or inconsistent total."""
    values: dict[str, object] = {
        "source": "rate_card",
        "source_reference": "rate-card-2026-08-22",
        "currency": "USD",
        "lines": (_input_line(),),
        "total": Decimal("0.00375"),
    }
    values.update(overrides)

    with pytest.raises((TypeError, ValueError), match=message):
        ExecutionCharge(**values)


def test_execution_charge_digest_is_deterministic_for_equivalent_decimal_and_dimension_values() -> None:
    """Fails when semantically identical exact charges produce different idempotency digests."""
    search_line = BillableLineItem(
        meter="web_search_requests",
        quantity=Decimal("2"),
        unit="request",
        unit_size=Decimal("1"),
        unit_price=Decimal("0.01"),
        amount=Decimal("0.02"),
    )
    first = ExecutionCharge(
        source="rate_card",
        source_reference="rate-card-2026-08-22",
        currency="USD",
        lines=(_input_line(), search_line),
        total=Decimal("0.0237500"),
    )
    second = ExecutionCharge(
        source="rate_card",
        source_reference="rate-card-2026-08-22",
        currency="USD",
        lines=(
            search_line,
            _input_line(
                quantity=Decimal("1250.0"),
                unit_size=Decimal("1000.00"),
                unit_price=Decimal("0.0030"),
                amount=Decimal("0.003750"),
                dimensions={"service_tier": "default", "model": "anthropic/claude-sonnet"},
            ),
        ),
        total=Decimal("0.02375"),
    )

    assert first.digest == second.digest
    assert first.to_payload()["digest"] == first.digest


def test_execution_charge_payload_never_rounds_high_precision_decimal_values() -> None:
    """Fails when canonical digest serialization rounds an exact provider amount."""
    exact_amount = Decimal("0.12345678901234567890123456789012345678900")
    charge = ExecutionCharge(
        source="provider_receipt",
        source_reference="usage.cost",
        currency="USD",
        lines=(
            BillableLineItem(
                meter="provider_request_total",
                quantity=Decimal(1),
                unit="request",
                unit_size=Decimal(1),
                unit_price=exact_amount,
                amount=exact_amount,
            ),
        ),
        total=exact_amount,
    )

    assert charge.to_payload()["total"] == "0.123456789012345678901234567890123456789"
    assert charge.to_payload()["lines"][0]["amount"] == "0.123456789012345678901234567890123456789"
