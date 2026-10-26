from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import uuid

import pytest

from framework.budget.admission import BudgetAdmissionCoordinator
from framework.budget.enforcement import (
    BudgetAdmissionDenied,
    BudgetAdmissionUnavailable,
    BudgetCounterFence,
    BudgetOperationInvariantError,
    BudgetOperationPlan,
)
from framework.budget.escrow import (
    BudgetRedisCapacityDenied,
    BudgetRedisNamespace,
    BudgetRedisRefillLease,
    BudgetRedisUnavailable,
    PostgresCapacityGrant,
)
from framework.budget.identity import (
    BudgetCounterSpec,
    BudgetPeriod,
    TenantShardIdentity,
    canonical_dimension_set_key,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.asyncio]


def _plan() -> BudgetOperationPlan:
    spec = BudgetCounterSpec(
        subject_key="a" * 64,
        counter_kind="primary",
        dimension_set_key=canonical_dimension_set_key({}),
        monthly_cap_usd=Decimal("100"),
        reservation_usd=Decimal("2"),
    )
    fence = BudgetCounterFence(
        spec=spec,
        counter_generation=1,
        policy_fingerprint="f" * 64,
        grant_sequence_watermark=0,
    )
    return BudgetOperationPlan(
        operation_id=uuid.uuid4(),
        event_key="attempt-1",
        period=BudgetPeriod(period_start=date(2026, 8, 1), next_period_start=date(2026, 9, 1)),
        tenant_shard_key="b" * 64,
        subject_key=spec.subject_key,
        attribution_subject_key=spec.subject_key,
        redis_epoch=1,
        reservation_token=uuid.uuid4(),
        reservation_digest="c" * 64,
        counters=(fence,),
    )


def _namespace() -> BudgetRedisNamespace:
    return BudgetRedisNamespace(
        shard=TenantShardIdentity(environment="test", tenant_shard_key="b" * 64),
        period_start=date(2026, 8, 1),
        primary_subject_key="a" * 64,
        redis_epoch=1,
    )


class _Escrow:
    def __init__(self, outcomes: list[Exception | None]) -> None:
        self.outcomes = outcomes
        self.calls = 0

    async def reserve(self, **_kwargs: object) -> None:
        outcome = self.outcomes[self.calls]
        self.calls += 1
        if outcome is not None:
            raise outcome


class _GrantApplier:
    def __init__(self) -> None:
        self.calls = 0

    async def apply(self, **_kwargs: object) -> bool:
        self.calls += 1
        return True


class _EpochPublisher:
    def __init__(self) -> None:
        self.calls = 0

    async def publish_epoch(self, *_args: object, **_kwargs: object) -> None:
        self.calls += 1


class _RefillCoordinator:
    def __init__(self, acquired: bool | list[bool] = True) -> None:
        self.acquired = [acquired] if isinstance(acquired, bool) else list(acquired)
        self.acquire_calls = 0
        self.releases = 0

    async def try_acquire(self, **_kwargs: object) -> BudgetRedisRefillLease | None:
        outcome = self.acquired[min(self.acquire_calls, len(self.acquired) - 1)]
        self.acquire_calls += 1
        if not outcome:
            return None
        return BudgetRedisRefillLease(key="lease", token=uuid.uuid4())

    async def release(self, _lease: BudgetRedisRefillLease) -> None:
        self.releases += 1


class _Store:
    def __init__(self, plan: BudgetOperationPlan, *, journal_exists: bool = True) -> None:
        self.plan = plan
        self.journal_exists = journal_exists
        self.refills = 0
        self.recovery = 0
        self.no_spend = 0
        self.applied = 0
        self.namespaces_published = 0
        self.watermarks: dict[str, int] = {}

    async def refill(self, **_kwargs: object) -> tuple[PostgresCapacityGrant, ...]:
        self.refills += 1
        counter = self.plan.counters[0]
        return (
            PostgresCapacityGrant(
                grant_id=uuid.uuid4(),
                counter_key=counter.spec.counter_key,
                generation=counter.counter_generation,
                grant_sequence=1,
                policy_fingerprint=counter.policy_fingerprint,
                amount_usd=Decimal("20"),
                proof_digest="d" * 64,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            ),
        )

    async def mark_grants_applied(self, **_kwargs: object) -> None:
        self.applied += 1

    async def mark_namespace_published(self, **_kwargs: object) -> None:
        self.namespaces_published += 1

    async def refresh_grant_watermarks(self, *, grant_sequence_by_counter: dict[str, int], **_kwargs: object) -> None:
        self.watermarks = grant_sequence_by_counter

    async def mark_recovery_required(self, **_kwargs: object) -> None:
        self.recovery += 1

    async def mark_proven_no_spend(self, **_kwargs: object) -> None:
        if not self.journal_exists:
            raise BudgetOperationInvariantError("Budget operation does not exist")
        self.no_spend += 1


def _coordinator(
    *, plan: BudgetOperationPlan, escrow: _Escrow, store: _Store, refill: _RefillCoordinator | None = None
) -> tuple[BudgetAdmissionCoordinator, _GrantApplier]:
    applier = _GrantApplier()
    epoch_publisher = _EpochPublisher()
    return (
        BudgetAdmissionCoordinator(
            store=store,
            escrow=escrow,  # type: ignore[arg-type]
            grant_applier=applier,  # type: ignore[arg-type]
            epoch_publisher=epoch_publisher,  # type: ignore[arg-type]
            refill_coordinator=refill or _RefillCoordinator(),  # type: ignore[arg-type]
            refill_wait_seconds=0,
        ),
        applier,
    )


async def _admit(coordinator: BudgetAdmissionCoordinator, plan: BudgetOperationPlan) -> BudgetOperationPlan:
    return await coordinator.admit(
        plan=plan,
        namespace=_namespace(),
        refill_usd_by_counter={plan.counters[0].spec.counter_key: Decimal("20")},
        grant_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        reservation_ttl_seconds=600,
    )


async def test_hot_path_reserves_once_without_postgres_refill() -> None:
    plan = _plan()
    store = _Store(plan)
    escrow = _Escrow([None])
    coordinator, applier = _coordinator(plan=plan, escrow=escrow, store=store)

    await _admit(coordinator, plan)

    assert escrow.calls == 1
    assert store.refills == 0
    assert applier.calls == 0


async def test_cold_path_performs_one_refill_then_one_retry() -> None:
    plan = _plan()
    store = _Store(plan)
    escrow = _Escrow([BudgetRedisCapacityDenied(0, available_units=0), None])
    refill = _RefillCoordinator()
    coordinator, applier = _coordinator(plan=plan, escrow=escrow, store=store, refill=refill)

    admitted_plan = await _admit(coordinator, plan)

    assert escrow.calls == 2
    assert store.refills == 1
    assert store.applied == 1
    assert store.watermarks == {plan.counters[0].spec.counter_key: 1}
    assert admitted_plan.counters[0].grant_sequence_watermark == 1
    assert applier.calls == 1
    assert refill.releases == 1


async def test_refill_waiter_can_refill_after_smaller_concurrent_attempt_releases_lease() -> None:
    plan = _plan()
    store = _Store(plan)
    escrow = _Escrow([BudgetRedisCapacityDenied(0, available_units=1), None])
    refill = _RefillCoordinator(acquired=[False, True])
    coordinator, applier = _coordinator(plan=plan, escrow=escrow, store=store, refill=refill)

    await _admit(coordinator, plan)

    assert refill.acquire_calls == 2
    assert store.refills == 1
    assert store.applied == 1
    assert applier.calls == 1
    assert refill.releases == 1


async def test_second_capacity_denial_is_a_hard_stop_without_provider_permission() -> None:
    plan = _plan()
    store = _Store(plan)
    escrow = _Escrow(
        [
            BudgetRedisCapacityDenied(0, available_units=0),
            BudgetRedisCapacityDenied(0, available_units=0),
        ]
    )
    coordinator, _applier = _coordinator(plan=plan, escrow=escrow, store=store)

    with pytest.raises(BudgetAdmissionDenied):
        await _admit(coordinator, plan)

    assert escrow.calls == 2
    assert store.no_spend == 1


async def test_second_capacity_denial_is_a_hard_stop_before_journal_exists() -> None:
    plan = _plan()
    store = _Store(plan, journal_exists=False)
    escrow = _Escrow(
        [
            BudgetRedisCapacityDenied(0, available_units=0),
            BudgetRedisCapacityDenied(0, available_units=0),
        ]
    )
    coordinator, _applier = _coordinator(plan=plan, escrow=escrow, store=store)

    with pytest.raises(BudgetAdmissionDenied):
        await _admit(coordinator, plan)

    assert escrow.calls == 2
    assert store.no_spend == 0


async def test_uncertain_redis_outcome_parks_operation_for_recovery() -> None:
    plan = _plan()
    store = _Store(plan)
    coordinator, _applier = _coordinator(
        plan=plan,
        escrow=_Escrow([BudgetRedisUnavailable("timeout")]),
        store=store,
    )

    with pytest.raises(BudgetAdmissionUnavailable):
        await _admit(coordinator, plan)

    assert store.recovery == 1
