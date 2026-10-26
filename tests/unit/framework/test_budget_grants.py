"""Conservation tests for durable PostgreSQL capacity grants."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest

from framework.budget.grants import (
    BudgetCounterEventFold,
    BudgetCounterFunding,
    BudgetGrantInvariantError,
    fold_counter_events,
    issue_capacity_grant,
)
from framework.budget.identity import TenantShardIdentity

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _funding(**updates: object) -> BudgetCounterFunding:
    values: dict[str, object] = {
        "shard": TenantShardIdentity.from_tenant_database(
            environment="test",
            tenant_database="tenant_one",
        ),
        "period_start": date(2026, 8, 1),
        "counter_key": "a" * 64,
        "counter_generation": 2,
        "policy_fingerprint": "f" * 64,
        "redis_epoch": 3,
        "next_grant_sequence": 7,
        "settlement_watermark": 10,
        "monthly_cap_usd": Decimal("100"),
        "committed_actual_usd": Decimal("20"),
        "unsettled_reserved_usd": Decimal("5"),
        "outstanding_granted_usd": Decimal("30"),
        "retained_recovery_usd": Decimal("10"),
    }
    values.update(updates)
    return BudgetCounterFunding(**values)  # type: ignore[arg-type]


def test_grantable_capacity_subtracts_every_authorized_or_stranded_bucket() -> None:
    funding = _funding()
    assert funding.accounted_usd == Decimal("65.00000000")
    assert funding.grantable_usd == Decimal("35.00000000")
    assert issue_capacity_grant(
        funding,
        refill_id=uuid.UUID(int=1),
        requested_usd=Decimal("50"),
        expires_at=datetime.now(timezone.utc) + timedelta(days=35),
    ).capacity_usd == Decimal("35.00000000")


def test_event_fold_moves_capacity_between_buckets_without_minting_it() -> None:
    funding = _funding(
        committed_actual_usd=Decimal("0"),
        unsettled_reserved_usd=Decimal("0"),
        outstanding_granted_usd=Decimal("10"),
        retained_recovery_usd=Decimal("0"),
    )
    events = (
        BudgetCounterEventFold(
            settlement_sequence=11,
            redis_epoch=3,
            counter_generation=2,
            event_kind="reserved",
            reserved_cost_usd=Decimal("6"),
        ),
        BudgetCounterEventFold(
            settlement_sequence=12,
            redis_epoch=3,
            counter_generation=2,
            event_kind="settled",
            reserved_cost_usd=Decimal("6"),
            actual_cost_usd=Decimal("4.0000000042"),
            redis_capacity_returned=True,
        ),
    )
    folded = fold_counter_events(funding, events)
    assert folded.funding.committed_actual_usd == Decimal("4.0000000042")
    assert folded.funding.unsettled_reserved_usd == Decimal("0.00000000")
    assert folded.funding.outstanding_granted_usd == Decimal("5.99999999")
    assert folded.funding.accounted_usd == Decimal("10.00000000")
    assert folded.settled_request_count == 1


def test_old_generation_release_stays_in_recovery_reserve() -> None:
    funding = _funding(
        committed_actual_usd=Decimal("0"),
        unsettled_reserved_usd=Decimal("0"),
        outstanding_granted_usd=Decimal("0"),
        retained_recovery_usd=Decimal("10"),
    )
    folded = fold_counter_events(
        funding,
        (
            BudgetCounterEventFold(
                settlement_sequence=11,
                redis_epoch=2,
                counter_generation=1,
                event_kind="reserved",
                reserved_cost_usd=Decimal("6"),
            ),
            BudgetCounterEventFold(
                settlement_sequence=12,
                redis_epoch=2,
                counter_generation=1,
                event_kind="released",
                reserved_cost_usd=Decimal("6"),
                redis_capacity_returned=False,
            ),
        ),
    )
    assert folded.funding.retained_recovery_usd == Decimal("10.00000000")
    assert folded.funding.unsettled_reserved_usd == Decimal("0.00000000")


def test_fold_rejects_events_that_exceed_prior_authorized_capacity() -> None:
    funding = _funding(
        committed_actual_usd=Decimal("0"),
        unsettled_reserved_usd=Decimal("0"),
        outstanding_granted_usd=Decimal("1"),
        retained_recovery_usd=Decimal("0"),
    )
    with pytest.raises(BudgetGrantInvariantError, match="exceed"):
        fold_counter_events(
            funding,
            (
                BudgetCounterEventFold(
                    settlement_sequence=11,
                    redis_epoch=3,
                    counter_generation=2,
                    event_kind="reserved",
                    reserved_cost_usd=Decimal("2"),
                ),
            ),
        )


def test_drained_capacity_may_not_exceed_what_the_authority_lent() -> None:
    """The authority never stops counting more capacity than it handed out.

    A drain reports what Redis gave up. If that were ever allowed to exceed the
    outstanding grant, the counter would regain capacity it never lent, and the
    cap could be spent twice.
    """

    import asyncio
    from datetime import date

    from framework.budget.grant_repository import (
        IdleBudgetCounter,
        return_drained_budget_capacity_in_session,
    )
    from framework.budget.grants import BudgetGrantInvariantError

    counter = IdleBudgetCounter(
        period_start=date(2026, 8, 1),
        counter_key="counter-1",
        subject_key="a" * 64,
        counter_generation=1,
        policy_fingerprint="f" * 64,
        redis_epoch=3,
        outstanding_granted_usd=Decimal("0.25000000"),
        version=7,
    )

    class _RefusingSession:
        async def execute(self, *_args, **_kwargs):
            raise AssertionError("the invariant must be refused before any write")

    with pytest.raises(BudgetGrantInvariantError):
        asyncio.run(
            return_drained_budget_capacity_in_session(
                _RefusingSession(),
                counter=counter,
                drained_usd=Decimal("0.30000000"),
            )
        )
