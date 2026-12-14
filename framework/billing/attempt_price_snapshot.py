"""Immutable pricing facts captured before a paid provider attempt starts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Any

from framework.billing.bedrock_billing_dimensions import bedrock_pricing_model_id
from framework.billing.canonical_json import canonical_json_digest
from framework.billing.execution_charges import BillableLineItem, require_exact_string
from framework.billing.pricing import CacheBucket, conservative_cache_rate
from framework.billing.provider_rate_cards import (
    DYNAMIC_PROVIDER_RATE_DIMENSIONS,
    ProviderRateCard,
    ProviderRateCardAmbiguityError,
    ProviderRateEntry,
    canonical_provider_rate_card_model_id,
)
from framework.utils.decimal_format import canonical_decimal

ATTEMPT_PRICE_SNAPSHOT_SCHEMA = "agentflow.attempt_price_snapshot.v1"
_SHA256_LENGTH = 64


def _exact_decimal(value: object, *, field_name: str, positive: bool = False) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, str)):
        raise ValueError(f"{field_name} must be an exact decimal value")
    try:
        parsed = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"{field_name} must be an exact decimal value") from exc
    if not parsed.is_finite() or parsed < 0 or (positive and parsed <= 0):
        qualifier = "positive and finite" if positive else "finite and non-negative"
        raise ValueError(f"{field_name} must be {qualifier}")
    return parsed


def _canonical_payload_decimal(value: object, *, field_name: str, positive: bool = False) -> Decimal:
    if type(value) is not str:
        raise ValueError(f"{field_name} must be a canonical decimal string")
    parsed = _exact_decimal(value, field_name=field_name, positive=positive)
    if canonical_decimal(parsed) != value:
        raise ValueError(f"{field_name} must be a canonical decimal string")
    return parsed


def _exact_dimensions(value: Mapping[str, str], *, field_name: str) -> Mapping[str, str]:
    if not isinstance(value, Mapping):
        raise TypeError(f"{field_name} must be a mapping")
    normalized: dict[str, str] = {}
    for key, item in value.items():
        exact_key = require_exact_string(key, field_name=f"{field_name} key")
        normalized[exact_key] = require_exact_string(item, field_name=f"{field_name}[{exact_key!r}]")
    return MappingProxyType(dict(sorted(normalized.items())))


@dataclass(frozen=True, slots=True)
class AttemptPriceRate:
    """One normalized unit price selected for an attempt."""

    meter: str
    unit: str
    unit_size: Decimal
    unit_price: Decimal
    rate_entry_id: str
    dimensions: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "meter", require_exact_string(self.meter, field_name="meter"))
        object.__setattr__(self, "unit", require_exact_string(self.unit, field_name="unit"))
        object.__setattr__(self, "unit_size", _exact_decimal(self.unit_size, field_name="unit_size", positive=True))
        object.__setattr__(self, "unit_price", _exact_decimal(self.unit_price, field_name="unit_price"))
        object.__setattr__(
            self,
            "rate_entry_id",
            require_exact_string(self.rate_entry_id, field_name="rate_entry_id"),
        )
        object.__setattr__(self, "dimensions", _exact_dimensions(self.dimensions, field_name="dimensions"))

    def to_payload(self) -> dict[str, object]:
        return {
            "meter": self.meter,
            "unit": self.unit,
            "unit_size": canonical_decimal(self.unit_size),
            "unit_price": canonical_decimal(self.unit_price),
            "rate_entry_id": self.rate_entry_id,
            "dimensions": dict(self.dimensions),
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> AttemptPriceRate:
        expected = {"meter", "unit", "unit_size", "unit_price", "rate_entry_id", "dimensions"}
        if set(payload) != expected:
            raise ValueError("attempt price rate has missing or unknown fields")
        return cls(
            meter=payload["meter"],
            unit=payload["unit"],
            unit_size=_canonical_payload_decimal(payload["unit_size"], field_name="unit_size", positive=True),
            unit_price=_canonical_payload_decimal(payload["unit_price"], field_name="unit_price"),
            rate_entry_id=payload["rate_entry_id"],
            dimensions=payload["dimensions"],
        )


@dataclass(frozen=True, slots=True)
class AttemptPriceSnapshot:
    """Self-contained price receipt fixed before provider I/O."""

    provider: str
    model_name: str
    operation: str
    currency: str
    pricing_source: str
    source_reference: str
    source_version: str
    source_effective_at: datetime
    source_digest: str
    request_dimensions: Mapping[str, str]
    rates: tuple[AttemptPriceRate, ...]
    conservative: bool
    ceiling_usd: Decimal
    digest: str = field(init=False)

    def __post_init__(self) -> None:
        for field_name in (
            "provider",
            "model_name",
            "operation",
            "pricing_source",
            "source_reference",
            "source_version",
        ):
            object.__setattr__(self, field_name, require_exact_string(getattr(self, field_name), field_name=field_name))
        if self.provider != self.provider.lower():
            raise ValueError("provider must be lowercase")
        if self.currency != "USD":
            raise ValueError("currency must be exactly USD")
        if not isinstance(self.source_effective_at, datetime) or self.source_effective_at.tzinfo is None:
            raise ValueError("source_effective_at must be timezone-aware")
        object.__setattr__(self, "source_effective_at", self.source_effective_at.astimezone(timezone.utc))
        if (
            type(self.source_digest) is not str
            or len(self.source_digest) != _SHA256_LENGTH
            or any(character not in "0123456789abcdef" for character in self.source_digest)
        ):
            raise ValueError("source_digest must be a lowercase SHA-256 digest")
        object.__setattr__(
            self,
            "request_dimensions",
            _exact_dimensions(self.request_dimensions, field_name="request_dimensions"),
        )
        if type(self.rates) is not tuple or not self.rates:
            raise ValueError("rates must contain at least one selected price")
        if any(not isinstance(rate, AttemptPriceRate) for rate in self.rates):
            raise TypeError("rates must contain only AttemptPriceRate values")
        digested_rates = sorted(
            ((canonical_json_digest(rate.to_payload()), rate) for rate in self.rates),
            key=lambda item: item[0],
        )
        if len({digest for digest, _rate in digested_rates}) != len(digested_rates):
            raise ValueError("rates cannot contain duplicate selected prices")
        object.__setattr__(self, "rates", tuple(rate for _digest, rate in digested_rates))
        if type(self.conservative) is not bool:
            raise TypeError("conservative must be a bool")
        object.__setattr__(
            self,
            "ceiling_usd",
            _exact_decimal(self.ceiling_usd, field_name="ceiling_usd"),
        )
        object.__setattr__(self, "digest", canonical_json_digest(self._payload_without_digest()))

    def _payload_without_digest(self) -> dict[str, object]:
        return {
            "schema": ATTEMPT_PRICE_SNAPSHOT_SCHEMA,
            "provider": self.provider,
            "model_name": self.model_name,
            "operation": self.operation,
            "currency": self.currency,
            "pricing_source": self.pricing_source,
            "source_reference": self.source_reference,
            "source_version": self.source_version,
            "source_effective_at": self.source_effective_at.isoformat(timespec="microseconds"),
            "source_digest": self.source_digest,
            "request_dimensions": dict(self.request_dimensions),
            "rates": [rate.to_payload() for rate in self.rates],
            "conservative": self.conservative,
            "ceiling_usd": canonical_decimal(self.ceiling_usd),
        }

    def to_payload(self) -> dict[str, object]:
        return {**self._payload_without_digest(), "digest": self.digest}

    def contains_charge_line(self, line: BillableLineItem) -> bool:
        """Return whether a billed line uses one of the captured rates exactly."""

        return any(
            rate.meter == line.meter
            and rate.unit == line.unit
            and rate.unit_size == line.unit_size
            and rate.unit_price == line.unit_price
            and rate.dimensions == line.dimensions
            and rate.rate_entry_id == line.rate_entry_id
            for rate in self.rates
        )

    def contains_conservative_cache_ceiling_line(self, line: BillableLineItem) -> bool:
        """Return whether an uncatalogued cache line uses the documented ceiling.

        A provider can report cache usage for a bucket it does not publish as a
        distinct rate. Such a line has no catalog entry id, but it is still
        bounded by the captured input rate: 1x for reads and 2x for writes.
        """

        cache_buckets: dict[str, CacheBucket] = {
            "cached_input_tokens": "cached",
            "cache_write_input_tokens": "cache_write",
        }
        bucket = cache_buckets.get(line.meter)
        if bucket is None or line.rate_entry_id is not None:
            return False
        return any(
            rate.meter == "input_tokens"
            and rate.unit == line.unit
            and rate.unit_size == line.unit_size
            and all(line.dimensions.get(key) == value for key, value in rate.dimensions.items())
            and line.unit_price == conservative_cache_rate(bucket, input_rate=rate.unit_price)
            for rate in self.rates
        )

    def contains_meter(self, meter: str) -> bool:
        """Return whether the snapshot captured any price for ``meter``."""

        return any(rate.meter == meter for rate in self.rates)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> AttemptPriceSnapshot:
        if not isinstance(payload, Mapping):
            raise TypeError("attempt price snapshot must be a mapping")
        expected = {
            "schema",
            "provider",
            "model_name",
            "operation",
            "currency",
            "pricing_source",
            "source_reference",
            "source_version",
            "source_effective_at",
            "source_digest",
            "request_dimensions",
            "rates",
            "conservative",
            "ceiling_usd",
            "digest",
        }
        if set(payload) != expected:
            raise ValueError("attempt price snapshot has missing or unknown fields")
        if payload["schema"] != ATTEMPT_PRICE_SNAPSHOT_SCHEMA:
            raise ValueError("attempt price snapshot schema is invalid")
        raw_rates = payload["rates"]
        if type(raw_rates) is not list:
            raise ValueError("attempt price snapshot rates must be a list")
        try:
            effective_at = datetime.fromisoformat(payload["source_effective_at"])
        except (TypeError, ValueError) as exc:
            raise ValueError("source_effective_at must be an ISO timestamp") from exc
        if (
            effective_at.utcoffset() != timezone.utc.utcoffset(effective_at)
            or effective_at.isoformat(timespec="microseconds") != payload["source_effective_at"]
        ):
            raise ValueError("source_effective_at must be a canonical UTC ISO timestamp")
        snapshot = cls(
            provider=payload["provider"],
            model_name=payload["model_name"],
            operation=payload["operation"],
            currency=payload["currency"],
            pricing_source=payload["pricing_source"],
            source_reference=payload["source_reference"],
            source_version=payload["source_version"],
            source_effective_at=effective_at,
            source_digest=payload["source_digest"],
            request_dimensions=payload["request_dimensions"],
            rates=tuple(AttemptPriceRate.from_payload(rate) for rate in raw_rates),
            conservative=payload["conservative"],
            ceiling_usd=_canonical_payload_decimal(payload["ceiling_usd"], field_name="ceiling_usd"),
        )
        if payload["digest"] != snapshot.digest:
            raise ValueError("attempt price snapshot digest does not match its content")
        return snapshot


def snapshot_provider_rate_card(
    *,
    rate_card: ProviderRateCard,
    model_name: str,
    operation: str,
    request_dimensions: Mapping[str, str],
    ceiling_usd: Decimal,
    conservative: bool,
    preserve_exact_bedrock_model: bool = False,
) -> AttemptPriceSnapshot:
    """Copy the applicable part of a rate card into tenant-local attempt evidence."""

    exact_operation = require_exact_string(operation, field_name="operation")
    # Bedrock cards use foundation-model keys; routing remains a separate
    # price dimension. Preserve the actual dispatch profile in the snapshot.
    pricing_model = (
        bedrock_pricing_model_id(model_name)
        if rate_card.provider == "bedrock" and not preserve_exact_bedrock_model
        else model_name
    )
    exact_model = canonical_provider_rate_card_model_id(
        rate_card=rate_card,
        model=pricing_model,
        operation=exact_operation,
    )
    dimensions = dict(_exact_dimensions(request_dimensions, field_name="request_dimensions"))
    entries = rate_card.entries_for_model_operation(exact_model, exact_operation)
    meters = sorted({entry.meter for entry in entries})
    selected_rates: list[ProviderRateEntry] = []
    for meter in meters:
        candidates = [
            entry
            for entry in entries
            if entry.meter == meter
            and all(
                dimensions.get(key) == value if key in dimensions else key in DYNAMIC_PROVIDER_RATE_DIMENSIONS
                for key, value in entry.dimensions.items()
            )
        ]
        if not candidates:
            # Optional meters can be published only for a route dimension this
            # request did not select. They must not make an otherwise priceable
            # request fail; required-meter completeness is owned by preflight.
            continue

        # A dynamic dimension may only become knowable after the provider has
        # accepted the request (for example the long-context tier selected from
        # final billable input, or the cache TTL actually used). Preserve one
        # most-specific candidate for every still-possible dynamic assignment.
        grouped: dict[tuple[tuple[str, str], ...], list[ProviderRateEntry]] = {}
        for entry in candidates:
            unresolved_assignment = tuple(
                sorted(
                    (key, value)
                    for key, value in entry.dimensions.items()
                    if key in DYNAMIC_PROVIDER_RATE_DIMENSIONS and key not in dimensions
                )
            )
            grouped.setdefault(unresolved_assignment, []).append(entry)
        for unresolved_assignment, group in grouped.items():
            specificity = max(len(entry.dimensions) for entry in group)
            most_specific = [entry for entry in group if len(entry.dimensions) == specificity]
            if len(most_specific) != 1:
                raise ProviderRateCardAmbiguityError(
                    f"Provider rate card {rate_card.rate_card_id!r} meter {meter!r} has equally specific "
                    f"matching entries for model {exact_model!r}, operation {exact_operation!r}, "
                    f"and unresolved dimensions {dict(unresolved_assignment)!r}"
                )
            selected_rates.append(most_specific[0])

    selected = tuple(selected_rates)
    if not selected:
        raise ValueError("rate card has no prices applicable to the attempt")
    return AttemptPriceSnapshot(
        provider=rate_card.provider,
        model_name=model_name,
        operation=operation,
        currency=rate_card.currency,
        pricing_source=rate_card.source,
        source_reference=rate_card.rate_card_id,
        source_version=rate_card.source_version,
        source_effective_at=rate_card.effective_from,
        source_digest=rate_card.digest,
        request_dimensions=request_dimensions,
        rates=tuple(
            AttemptPriceRate(
                meter=entry.meter,
                unit=entry.unit,
                unit_size=entry.unit_size,
                unit_price=entry.unit_price,
                rate_entry_id=entry.digest,
                dimensions=entry.dimensions,
            )
            for entry in selected
        ),
        conservative=conservative,
        ceiling_usd=ceiling_usd,
    )


__all__ = [
    "ATTEMPT_PRICE_SNAPSHOT_SCHEMA",
    "AttemptPriceRate",
    "AttemptPriceSnapshot",
    "snapshot_provider_rate_card",
]
