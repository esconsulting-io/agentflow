"""Contracts for canonical tenant-local budget identities."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from framework.budget.context import BudgetContext, BudgetSubject
from framework.budget.identity import (
    BudgetCounterSpec,
    BudgetPeriod,
    TenantShardIdentity,
    canonical_budget_subject_key,
    canonical_dimension_set_key,
    validate_counter_set,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _counter(*, subject_key: str, kind: str, dimensions: dict[str, str]) -> BudgetCounterSpec:
    return BudgetCounterSpec(
        subject_key=subject_key,
        counter_kind=kind,
        dimension_set_key=canonical_dimension_set_key(dimensions),
        monthly_cap_usd=Decimal("10"),
        reservation_usd=Decimal("1"),
        dimensions=tuple(dimensions.items()),
    )


def test_budget_period_is_captured_once_in_utc() -> None:
    period = BudgetPeriod.from_instant(datetime(2026, 9, 1, 0, 30, tzinfo=timezone.utc))
    assert period.period_start.isoformat() == "2026-09-01"
    assert period.next_period_start.isoformat() == "2026-10-01"
    assert period.contains(datetime(2026, 9, 30, 23, 59, tzinfo=timezone.utc))
    assert not period.contains(datetime(2026, 10, 1, tzinfo=timezone.utc))


def test_tenant_shard_key_is_fixed_width_and_environment_bound() -> None:
    dev = TenantShardIdentity.from_tenant_database(environment="dev", tenant_database="tenant_one")
    prod = TenantShardIdentity.from_tenant_database(environment="prod", tenant_database="tenant_one")
    assert len(dev.tenant_shard_key) == 64
    assert dev.tenant_shard_key == prod.tenant_shard_key
    assert dev.environment != prod.environment


def test_counter_set_is_primary_subject_local_sorted_and_bounded() -> None:
    subject = BudgetSubject(provider="default", subjectType="tenant", subjectId="tenant_one")
    context = BudgetContext(provider="default", primarySubject=subject)
    subject_key = canonical_budget_subject_key(context)
    primary = _counter(subject_key=subject_key, kind="primary", dimensions={})
    user = _counter(subject_key=subject_key, kind="user", dimensions={"user_id": "user-1"})
    assert validate_counter_set((user, primary)) == tuple(sorted((primary, user), key=lambda item: item.counter_key))

    with pytest.raises(ValueError, match="between one and 1"):
        validate_counter_set((primary, user), provider_maximum=1)


def test_counter_set_rejects_cross_subject_composition() -> None:
    first = _counter(subject_key="a" * 64, kind="primary", dimensions={})
    second = _counter(subject_key="b" * 64, kind="user", dimensions={"user_id": "user-1"})
    with pytest.raises(ValueError, match="one primary subject"):
        validate_counter_set((first, second))
