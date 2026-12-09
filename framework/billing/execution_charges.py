"""Exact, provider-agnostic execution charge domain."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
import hashlib
import json
from types import MappingProxyType
from typing import Any, Literal, get_args

from framework.utils.validation import is_exact_str

ChargeSource = Literal["rate_card", "provider_receipt", "estimated_ceiling"]
CHARGE_SOURCES = frozenset(get_args(ChargeSource))
ESTIMATED_CEILING_METER = "estimated_request_ceiling"


def _require_exact_decimal(
    value: object,
    *,
    field_name: str,
    strictly_positive: bool = False,
) -> Decimal:
    if not isinstance(value, Decimal):
        raise TypeError(f"{field_name} must be a Decimal")
    if not value.is_finite() or value < 0 or (strictly_positive and value == 0):
        qualifier = "positive" if strictly_positive else "non-negative"
        raise ValueError(f"{field_name} must be finite and {qualifier}")
    return value


def require_exact_string(value: object, *, field_name: str) -> str:
    if type(value) is not str or not is_exact_str(value):
        raise ValueError(f"{field_name} must be a non-empty, unpadded string")
    return value


def canonical_decimal(value: Decimal) -> str:
    rendered = format(value, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return "0" if rendered in {"", "-0"} else rendered


@dataclass(frozen=True, slots=True)
class BillableLineItem:
    """One factual provider meter priced in exact decimal units."""

    meter: str
    quantity: Decimal
    unit: str
    unit_size: Decimal
    unit_price: Decimal
    amount: Decimal
    rate_entry_id: str | None = None
    dimensions: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        require_exact_string(self.meter, field_name="meter")
        require_exact_string(self.unit, field_name="unit")
        quantity = _require_exact_decimal(self.quantity, field_name="quantity")
        unit_size = _require_exact_decimal(self.unit_size, field_name="unit_size", strictly_positive=True)
        unit_price = _require_exact_decimal(self.unit_price, field_name="unit_price")
        amount = _require_exact_decimal(self.amount, field_name="amount")
        if Fraction(amount) != Fraction(quantity) * Fraction(unit_price) / Fraction(unit_size):
            raise ValueError("amount must exactly equal quantity * unit_price / unit_size")
        if self.rate_entry_id is not None:
            require_exact_string(self.rate_entry_id, field_name="rate_entry_id")
        if not isinstance(self.dimensions, Mapping):
            raise TypeError("dimensions must be a mapping of exact string keys to exact string values")
        canonical_dimensions: dict[str, str] = {}
        for key, value in self.dimensions.items():
            canonical_key = require_exact_string(key, field_name="dimension key")
            canonical_value = require_exact_string(value, field_name=f"dimensions[{canonical_key!r}]")
            canonical_dimensions[canonical_key] = canonical_value
        object.__setattr__(self, "dimensions", MappingProxyType(dict(sorted(canonical_dimensions.items()))))

    def __deepcopy__(self, _memo: dict[int, object]) -> BillableLineItem:
        return self

    def to_payload(self) -> dict[str, object]:
        return {
            "meter": self.meter,
            "quantity": canonical_decimal(self.quantity),
            "unit": self.unit,
            "unit_size": canonical_decimal(self.unit_size),
            "unit_price": canonical_decimal(self.unit_price),
            "amount": canonical_decimal(self.amount),
            "rate_entry_id": self.rate_entry_id,
            "dimensions": dict(self.dimensions),
        }


@dataclass(frozen=True, slots=True)
class ExecutionCharge:
    """Authoritative charge for one provider execution.

    ``rate_card`` and ``provider_receipt`` are exact. ``estimated_ceiling`` is
    the one degraded mode: an explicitly flagged conservative upper bound
    recorded when the provider was already paid but its exact charge could not
    be resolved. It is never silently substituted for an exact source — the
    source travels with the charge, its digest, and the persisted row.
    """

    source: ChargeSource
    lines: tuple[BillableLineItem, ...]
    total: Decimal
    source_reference: str | None = None
    currency: str = "USD"
    digest: str = field(init=False)

    def __post_init__(self) -> None:
        if self.source not in CHARGE_SOURCES:
            raise ValueError(f"source must be one of {sorted(CHARGE_SOURCES)}")
        if self.currency != "USD":
            raise ValueError("currency must be exactly 'USD'")
        if type(self.lines) is not tuple or not self.lines:
            raise ValueError("lines must contain at least one billable line item")
        if any(not isinstance(line, BillableLineItem) for line in self.lines):
            raise TypeError("lines must contain only BillableLineItem values")
        total = _require_exact_decimal(self.total, field_name="total")
        if Fraction(total) != sum((Fraction(line.amount) for line in self.lines), Fraction(0)):
            raise ValueError("total must exactly equal the sum of line amounts")
        if self.source_reference is not None:
            require_exact_string(self.source_reference, field_name="source_reference")
        object.__setattr__(self, "digest", self._compute_digest())

    @property
    def total_cost_usd(self) -> Decimal:
        return self.total

    def __deepcopy__(self, _memo: dict[int, object]) -> ExecutionCharge:
        return self

    def _canonical_payload(self) -> dict[str, Any]:
        line_payloads = [line.to_payload() for line in self.lines]
        line_payloads.sort(key=lambda line: json.dumps(line, ensure_ascii=True, separators=(",", ":"), sort_keys=True))
        return {
            "schema": "agentflow.execution_charge.v1",
            "source": self.source,
            "source_reference": self.source_reference,
            "currency": self.currency,
            "lines": line_payloads,
            "total": canonical_decimal(self.total),
        }

    def _compute_digest(self) -> str:
        encoded = json.dumps(
            self._canonical_payload(),
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def to_payload(self) -> dict[str, Any]:
        return {**self._canonical_payload(), "digest": self.digest}


def as_estimated_ceiling(charge: ExecutionCharge) -> ExecutionCharge:
    """Re-flag an already priced charge as a conservative estimated ceiling."""
    if charge.source == "estimated_ceiling":
        return charge
    return ExecutionCharge(
        source="estimated_ceiling",
        lines=charge.lines,
        total=charge.total,
        source_reference=charge.source_reference,
        currency=charge.currency,
    )


def request_ceiling_charge(
    *,
    amount: Decimal,
    reference: str,
    dimensions: Mapping[str, str],
) -> ExecutionCharge:
    """Bound one unpriceable paid execution by a request-level ceiling.

    Used when no per-meter basis survives — the reserved budget capacity or a
    documented conservative bound is the only evidence of what was spent. The
    single line carries no token allocation because none was observed.
    """
    return ExecutionCharge(
        source="estimated_ceiling",
        source_reference=reference,
        lines=(
            BillableLineItem(
                meter=ESTIMATED_CEILING_METER,
                quantity=Decimal(1),
                unit="request",
                unit_size=Decimal(1),
                unit_price=amount,
                amount=amount,
                dimensions=dimensions,
            ),
        ),
        total=amount,
    )


__all__ = [
    "CHARGE_SOURCES",
    "ESTIMATED_CEILING_METER",
    "BillableLineItem",
    "ChargeSource",
    "ExecutionCharge",
    "as_estimated_ceiling",
    "request_ceiling_charge",
]
