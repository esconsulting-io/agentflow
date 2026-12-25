"""Canonical identities and exact value contracts for budget enforcement."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
import re

from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.budget.policy import exact_usd
from agentflow_core.plugins.budget_context import BudgetContext, BudgetSubject

MAX_BUDGET_COUNTERS_PER_OPERATION = 16
_KEY_SCHEMA_VERSION = 1
_SHA256_LENGTH = 64
_KEY_SEGMENT = re.compile(r"^[a-z0-9_-]+$")


def require_sha256_digest(value: str, *, field_name: str) -> str:
    """Require the fixed-width lowercase digest used by durable and Redis keys."""

    if len(value) != _SHA256_LENGTH or any(character not in "0123456789abcdef" for character in value):
        raise ValueError(f"{field_name} must be a lowercase SHA-256 digest")
    return value


def _canonical_digest(kind: str, value: object) -> str:
    """Version- and kind-scoped SHA-256 over the shared canonical JSON bytes.

    The encoding is the contract in ``framework/artifacts/json_contract.py``;
    what belongs to this module is the ``[schema_version, kind, value]``
    envelope, which is what keeps two different budget dimensions from
    colliding on the same digest.
    """
    return canonical_json_hash([_KEY_SCHEMA_VERSION, kind, value])


@dataclass(frozen=True, slots=True)
class BudgetPeriod:
    """UTC calendar-month identity captured once before provider admission."""

    period_start: date
    next_period_start: date

    def __post_init__(self) -> None:
        if self.period_start.day != 1 or self.next_period_start.day != 1:
            raise ValueError("Budget period boundaries must be first-of-month dates")
        if self.next_period_start <= self.period_start:
            raise ValueError("Budget period end must follow its start")

    @classmethod
    def from_instant(cls, instant: datetime) -> BudgetPeriod:
        if instant.tzinfo is None or instant.utcoffset() is None:
            raise ValueError("Budget period instant must be timezone-aware")
        utc_instant = instant.astimezone(timezone.utc)
        start = date(utc_instant.year, utc_instant.month, 1)
        next_start = (
            date(utc_instant.year + 1, 1, 1)
            if utc_instant.month == 12
            else date(utc_instant.year, utc_instant.month + 1, 1)
        )
        return cls(period_start=start, next_period_start=next_start)

    def contains(self, instant: datetime) -> bool:
        if instant.tzinfo is None or instant.utcoffset() is None:
            return False
        candidate = instant.astimezone(timezone.utc).date()
        return self.period_start <= candidate < self.next_period_start


@dataclass(frozen=True, slots=True)
class TenantShardIdentity:
    """Authenticated database shard identity used only for cross-tenant Redis isolation."""

    environment: str
    tenant_shard_key: str

    def __post_init__(self) -> None:
        if not self.environment or not _KEY_SEGMENT.fullmatch(self.environment):
            raise ValueError("environment must be a normalized key segment")
        require_sha256_digest(self.tenant_shard_key, field_name="tenant_shard_key")

    @classmethod
    def from_tenant_database(cls, *, environment: str, tenant_database: str) -> TenantShardIdentity:
        normalized_environment = environment.strip().lower()
        normalized_database = tenant_database.strip().lower()
        if not normalized_database or not _KEY_SEGMENT.fullmatch(normalized_database):
            raise ValueError("tenant_database must be a normalized tenant database name")
        return cls(
            environment=normalized_environment,
            tenant_shard_key=_canonical_digest("tenant_database", normalized_database),
        )


def canonical_budget_subject_key_for(subject: BudgetSubject, *, context_provider: str) -> str:
    """Return a stable key from trusted identity, excluding mutable labels."""

    if subject.provider != context_provider:
        raise ValueError("Budget subject provider must match its context provider")
    return _canonical_digest(
        "budget_subject",
        [context_provider, subject.provider, subject.subject_type, subject.subject_id],
    )


def canonical_budget_subject_key(context: BudgetContext) -> str:
    return canonical_budget_subject_key_for(context.funder_subject, context_provider=context.provider)


def canonical_dimension_set_key(dimensions: Mapping[str, str]) -> str:
    """Return the fixed-width identity for a registered normalized dimension set."""

    normalized: dict[str, str] = {}
    for raw_name, raw_value in dimensions.items():
        if not raw_name or raw_name != raw_name.strip():
            raise ValueError("Budget dimension names must be normalized non-empty strings")
        if not raw_value or raw_value != raw_value.strip():
            raise ValueError("Budget dimension values must be normalized non-empty strings")
        normalized[raw_name] = raw_value
    return _canonical_digest("budget_dimensions", normalized)


def canonical_reporting_lineage_key(context: BudgetContext) -> str:
    return _canonical_digest(
        "budget_reporting_lineage",
        [[entry.provider, entry.subject_type, entry.subject_id] for entry in context.reporting_lineage],
    )


def canonical_counter_key(*, subject_key: str, counter_kind: str, dimension_set_key: str) -> str:
    require_sha256_digest(subject_key, field_name="subject_key")
    require_sha256_digest(dimension_set_key, field_name="dimension_set_key")
    if not counter_kind or counter_kind != counter_kind.strip():
        raise ValueError("counter_kind must be a normalized non-empty string")
    return _canonical_digest("budget_counter", [subject_key, counter_kind, dimension_set_key])


@dataclass(frozen=True, slots=True)
class BudgetCounterSpec:
    """One bounded counter resolved before a provider attempt."""

    subject_key: str
    counter_kind: str
    dimension_set_key: str
    monthly_cap_usd: Decimal
    reservation_usd: Decimal
    dimensions: tuple[tuple[str, str], ...] = ()
    counter_key: str = field(init=False)

    def __post_init__(self) -> None:
        require_sha256_digest(self.subject_key, field_name="subject_key")
        require_sha256_digest(self.dimension_set_key, field_name="dimension_set_key")
        monthly_cap = exact_usd(self.monthly_cap_usd)
        reservation = exact_usd(self.reservation_usd)
        if reservation <= 0:
            raise ValueError("reservation_usd must be positive")
        normalized_dimensions = tuple(sorted(self.dimensions))
        if len({name for name, _value in normalized_dimensions}) != len(normalized_dimensions):
            raise ValueError("Budget counter dimensions must have unique names")
        if canonical_dimension_set_key(dict(normalized_dimensions)) != self.dimension_set_key:
            raise ValueError("Budget counter dimensions do not match dimension_set_key")
        object.__setattr__(self, "monthly_cap_usd", monthly_cap)
        object.__setattr__(self, "reservation_usd", reservation)
        object.__setattr__(self, "dimensions", normalized_dimensions)
        object.__setattr__(
            self,
            "counter_key",
            canonical_counter_key(
                subject_key=self.subject_key,
                counter_kind=self.counter_kind,
                dimension_set_key=self.dimension_set_key,
            ),
        )


def validate_counter_set(
    counters: tuple[BudgetCounterSpec, ...],
    *,
    provider_maximum: int = MAX_BUDGET_COUNTERS_PER_OPERATION,
) -> tuple[BudgetCounterSpec, ...]:
    """Return canonical order after enforcing the provider and platform bounds."""

    maximum = min(MAX_BUDGET_COUNTERS_PER_OPERATION, provider_maximum)
    if maximum <= 0:
        raise ValueError("provider_maximum must be positive")
    if not counters or len(counters) > maximum:
        raise ValueError(f"Budget admission requires between one and {maximum} counters")
    ordered = tuple(sorted(counters, key=lambda counter: counter.counter_key))
    if len({counter.counter_key for counter in ordered}) != len(ordered):
        raise ValueError("Budget counters must be unique")
    subject_key = ordered[0].subject_key
    if any(counter.subject_key != subject_key for counter in ordered):
        raise ValueError("Every budget counter must belong to one primary subject")
    return ordered


__all__ = [
    "BudgetCounterSpec",
    "BudgetPeriod",
    "MAX_BUDGET_COUNTERS_PER_OPERATION",
    "TenantShardIdentity",
    "canonical_budget_subject_key",
    "canonical_budget_subject_key_for",
    "canonical_counter_key",
    "canonical_dimension_set_key",
    "canonical_reporting_lineage_key",
    "require_sha256_digest",
    "validate_counter_set",
]
