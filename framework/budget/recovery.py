"""Bounded PostgreSQL-authorized recovery for the Redis budget admission plane."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from typing import Any

from framework.budget.escrow import _MONEY_SCALE, BudgetRedisNamespace, RedisBudgetRecoveryFence
from framework.budget.grant_repository import (
    BudgetRecoveryProgress,
    activate_budget_redis_epoch_in_session,
    begin_budget_redis_recovery_in_session,
    fence_stale_budget_grants_batch_in_session,
    get_budget_recovery_progress_in_session,
    load_budget_recovery_namespaces_in_session,
    mark_budget_recovery_namespace_published_in_session,
    reclaim_retained_budget_capacity_batch_in_session,
    retain_budget_grants_for_recovery_batch_in_session,
)
from framework.budget.identity import TenantShardIdentity
from framework.budget.policy import exact_usd
from framework.budget.reconciliation import fold_next_budget_counter_batch_in_session

SessionFactory = Callable[[], AbstractAsyncContextManager[Any]]


@dataclass(frozen=True, slots=True)
class BudgetRecoveryRun:
    published_namespaces: int
    retained_balances: int
    fenced_grants: int
    folded_events: int
    reclaimed_balances: int
    activated: bool
    progress: BudgetRecoveryProgress


def _recovery_digest(progress: BudgetRecoveryProgress) -> str:
    payload = json.dumps(asdict(progress), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


async def run_budget_redis_recovery(
    *,
    session_factory: SessionFactory,
    redis_client: Any,
    shard: TenantShardIdentity,
    batch_size: int = 500,
    max_batches: int = 10,
) -> BudgetRecoveryRun:
    """Advance recovery with bounded transactions and externally proven epoch publication."""

    if batch_size <= 0 or batch_size > 500 or max_batches <= 0 or max_batches > 100:
        raise ValueError("Budget recovery requires batch_size 1..500 and max_batches 1..100")
    fence = RedisBudgetRecoveryFence(redis_client)
    published = retained = fenced = folded = reclaimed = 0
    expires_at = datetime.now(timezone.utc) + timedelta(days=75)

    for _index in range(max_batches):
        async with session_factory() as session:
            progress = await get_budget_recovery_progress_in_session(session)
            if progress.state == "active" and progress.retained_balance_count > 0:
                await begin_budget_redis_recovery_in_session(session)
                await session.commit()
                progress = await get_budget_recovery_progress_in_session(session)
            if progress.state == "recovering":
                result = await retain_budget_grants_for_recovery_batch_in_session(
                    session,
                    limit=batch_size,
                )
                retained += result.retained_balance_count
                await session.commit()

        async with session_factory() as session:
            namespaces = await load_budget_recovery_namespaces_in_session(
                session,
                limit=batch_size,
            )
        for pending in namespaces:
            namespace = BudgetRedisNamespace(
                shard=shard,
                period_start=pending.period_start,
                primary_subject_key=pending.subject_key,
                redis_epoch=pending.redis_epoch,
            )
            await fence.publish_epoch(namespace, expires_at=expires_at)
            async with session_factory() as session:
                published += await mark_budget_recovery_namespace_published_in_session(
                    session,
                    namespace=pending,
                )
                await session.commit()

        async with session_factory() as session:
            progress = await get_budget_recovery_progress_in_session(session)
            if progress.state == "recovering":
                fenced += await fence_stale_budget_grants_batch_in_session(
                    session,
                    limit=batch_size,
                )
                folded += await fold_next_budget_counter_batch_in_session(
                    session,
                    limit=batch_size,
                )
                reclaimed += await reclaim_retained_budget_capacity_batch_in_session(
                    session,
                    limit=batch_size,
                )
                await session.commit()

        async with session_factory() as session:
            progress = await get_budget_recovery_progress_in_session(session)
        if not namespaces and progress.state != "recovering":
            break
        if progress.state == "recovering" and all(
            value == 0
            for value in (
                progress.stale_recovery_balance_count,
                progress.unpublished_balance_count,
                progress.stale_grant_count,
                progress.pending_event_count,
                progress.retained_balance_count,
            )
        ):
            async with session_factory() as session:
                await activate_budget_redis_epoch_in_session(
                    session,
                    expected_epoch=progress.redis_epoch,
                    recovery_digest=_recovery_digest(progress),
                )
                await session.commit()
            async with session_factory() as session:
                progress = await get_budget_recovery_progress_in_session(session)
            return BudgetRecoveryRun(published, retained, fenced, folded, reclaimed, True, progress)

    async with session_factory() as session:
        progress = await get_budget_recovery_progress_in_session(session)
    return BudgetRecoveryRun(published, retained, fenced, folded, reclaimed, False, progress)


__all__ = ["BudgetRecoveryRun", "run_budget_redis_recovery"]


@dataclass(frozen=True, slots=True)
class BudgetIdleCapacityResult:
    """Outcome of one bounded sweep for lent capacity that was never used."""

    counters_examined: int
    counters_returned: int
    returned_usd: Decimal


async def return_idle_budget_capacity(
    *,
    session_factory: Callable[[], AbstractAsyncContextManager[Any]],
    redis_client: Any,
    shard: TenantShardIdentity,
    idle_after: timedelta = timedelta(minutes=15),
    limit: int = 100,
) -> BudgetIdleCapacityResult:
    """Return capacity that was lent to Redis and never spent.

    A grant hands capacity to Redis so admission can answer without a PostgreSQL
    round trip, and the authority counts it against the cap for as long as it is
    out there, because Redis may hand it out at any moment. Until now nothing
    took it back: a counter that went quiet held its remainder for the rest of
    the period, which on a small cap is enough to refuse every later request.

    Redis gives the capacity up first, and only then is the authority told. That
    order is what keeps the cap safe. A crash in between leaves capacity that
    nobody can spend and that the authority still counts - wasteful, but it
    cannot overspend, and the next sweep drains what is left and corrects the
    balance. The reverse order would let the authority lend the same capacity
    twice.

    Counters with a reservation in flight, unfolded events, or recent activity
    are left alone: their remainder is working capital, not waste.
    """

    from framework.budget.escrow import RedisBudgetGrantApplier
    from framework.budget.grant_repository import (
        load_idle_granted_counters_in_session,
        return_drained_budget_capacity_in_session,
    )

    applier = RedisBudgetGrantApplier(redis_client)
    async with session_factory() as session:
        idle = await load_idle_granted_counters_in_session(session, idle_after=idle_after, limit=limit)

    returned_usd = Decimal("0")
    returned_counters = 0
    for counter in idle:
        namespace = BudgetRedisNamespace(
            shard=shard,
            period_start=counter.period_start,
            primary_subject_key=counter.subject_key,
            redis_epoch=counter.redis_epoch,
        )
        drained_units = await applier.drain_idle_capacity(
            namespace=namespace,
            counter_key=counter.counter_key,
            generation=str(counter.counter_generation),
            policy_fingerprint=counter.policy_fingerprint,
        )
        if drained_units is None:
            # Not ours to touch: the epoch path owns fenced and blocked counters.
            continue
        if drained_units == 0:
            # Redis no longer holds capacity this counter is still charged for -
            # a drain that was interrupted, or a Redis lifetime that ended. With
            # nothing in flight, nobody can spend it, so the authority stops
            # counting it rather than holding it for the rest of the period.
            drained_usd = counter.outstanding_granted_usd
        else:
            drained_usd = exact_usd(Decimal(drained_units) / _MONEY_SCALE)
        # Redis cannot hand this out any more, so the authority may stop
        # counting it - but never more than it believes is outstanding.
        drained_usd = min(drained_usd, counter.outstanding_granted_usd)
        async with session_factory() as session:
            applied = await return_drained_budget_capacity_in_session(
                session,
                counter=counter,
                drained_usd=drained_usd,
            )
            await session.commit()
        if applied:
            returned_counters += 1
            returned_usd += drained_usd
    return BudgetIdleCapacityResult(
        counters_examined=len(idle),
        counters_returned=returned_counters,
        returned_usd=exact_usd(returned_usd),
    )
