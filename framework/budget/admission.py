"""Fail-closed Redis admission with one bounded PostgreSQL refill and one retry."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from typing import Any, AsyncContextManager, Protocol
import uuid

from sqlalchemy.exc import SQLAlchemyError

from framework.budget.enforcement import (
    BudgetAdmissionDenied,
    BudgetAdmissionUnavailable,
    BudgetOperationInvariantError,
    BudgetOperationPlan,
    mark_budget_operation_proven_no_spend_in_session,
    mark_budget_operation_recovery_required_in_session,
    refresh_planned_operation_grant_watermarks_in_session,
)
from framework.budget.escrow import (
    BudgetRedisCapacityDenied,
    BudgetRedisFenceMismatch,
    BudgetRedisGrantConflict,
    BudgetRedisNamespace,
    BudgetRedisOperationConflict,
    BudgetRedisUnavailable,
    PostgresCapacityGrant,
    RedisBudgetEscrow,
    RedisBudgetGrantApplier,
    RedisBudgetRecoveryFence,
    RedisBudgetRefillCoordinator,
)
from framework.budget.grant_repository import (
    BudgetRecoveryNamespace,
    issue_capacity_grants_in_session,
    mark_budget_recovery_namespace_published_in_session,
    mark_capacity_grants_applied_in_session,
)
from framework.budget.grants import BudgetGrantInvariantError
from framework.budget.identity import TenantShardIdentity
from framework.budget.policy import exact_usd


class BudgetAdmissionStore(Protocol):
    async def refill(
        self,
        *,
        plan: BudgetOperationPlan,
        refill_id: uuid.UUID,
        requested_usd_by_counter: dict[str, Decimal],
        expires_at: datetime,
    ) -> tuple[PostgresCapacityGrant, ...]: ...

    async def mark_grants_applied(
        self,
        *,
        plan: BudgetOperationPlan,
        grants: tuple[PostgresCapacityGrant, ...],
    ) -> None: ...

    async def mark_namespace_published(
        self,
        *,
        plan: BudgetOperationPlan,
        namespace: BudgetRedisNamespace,
    ) -> None: ...

    async def refresh_grant_watermarks(
        self,
        *,
        plan: BudgetOperationPlan,
        grant_sequence_by_counter: dict[str, int],
    ) -> None: ...

    async def mark_recovery_required(self, *, plan: BudgetOperationPlan) -> None: ...

    async def mark_proven_no_spend(self, *, plan: BudgetOperationPlan) -> None: ...


class PostgresBudgetAdmissionStore:
    """Short-transaction adapter over the canonical PostgreSQL journal."""

    def __init__(
        self,
        session_factory: Callable[[], AsyncContextManager[Any]],
        *,
        shard: TenantShardIdentity,
    ) -> None:
        self._session_factory = session_factory
        self._shard = shard

    def _validate_shard(self, plan: BudgetOperationPlan) -> None:
        if plan.tenant_shard_key != self._shard.tenant_shard_key:
            raise BudgetAdmissionUnavailable("Budget operation belongs to a different tenant shard")

    async def refill(
        self,
        *,
        plan: BudgetOperationPlan,
        refill_id: uuid.UUID,
        requested_usd_by_counter: dict[str, Decimal],
        expires_at: datetime,
    ) -> tuple[PostgresCapacityGrant, ...]:
        self._validate_shard(plan)
        async with self._session_factory() as session:
            records = await issue_capacity_grants_in_session(
                session,
                shard=self._shard,
                period_start=plan.period.period_start,
                refill_id=refill_id,
                requested_usd_by_counter=requested_usd_by_counter,
                expires_at=expires_at,
            )
            await session.commit()
        return tuple(
            PostgresCapacityGrant(
                grant_id=record.grant_id,
                counter_key=record.intent.counter_key,
                generation=record.intent.counter_generation,
                grant_sequence=record.intent.grant_sequence,
                policy_fingerprint=record.intent.policy_fingerprint,
                amount_usd=record.intent.capacity_usd,
                proof_digest=record.intent.proof_digest,
                expires_at=record.intent.expires_at,
            )
            for record in records
        )

    async def mark_grants_applied(
        self,
        *,
        plan: BudgetOperationPlan,
        grants: tuple[PostgresCapacityGrant, ...],
    ) -> None:
        self._validate_shard(plan)
        async with self._session_factory() as session:
            await mark_capacity_grants_applied_in_session(
                session,
                grants=tuple((plan.period.period_start, grant.grant_id) for grant in grants),
            )
            await session.commit()

    async def mark_namespace_published(
        self,
        *,
        plan: BudgetOperationPlan,
        namespace: BudgetRedisNamespace,
    ) -> None:
        self._validate_shard(plan)
        async with self._session_factory() as session:
            await mark_budget_recovery_namespace_published_in_session(
                session,
                namespace=BudgetRecoveryNamespace(
                    period_start=namespace.period_start,
                    subject_key=namespace.primary_subject_key,
                    counter_keys=tuple(counter.spec.counter_key for counter in plan.counters),
                    redis_epoch=namespace.redis_epoch,
                ),
            )
            await session.commit()

    async def refresh_grant_watermarks(
        self,
        *,
        plan: BudgetOperationPlan,
        grant_sequence_by_counter: dict[str, int],
    ) -> None:
        self._validate_shard(plan)
        async with self._session_factory() as session:
            await refresh_planned_operation_grant_watermarks_in_session(
                session,
                plan=plan,
                grant_sequence_by_counter=grant_sequence_by_counter,
            )
            await session.commit()

    async def mark_recovery_required(self, *, plan: BudgetOperationPlan) -> None:
        self._validate_shard(plan)
        async with self._session_factory() as session:
            await mark_budget_operation_recovery_required_in_session(session, plan=plan)
            await session.commit()

    async def mark_proven_no_spend(self, *, plan: BudgetOperationPlan) -> None:
        self._validate_shard(plan)
        async with self._session_factory() as session:
            await mark_budget_operation_proven_no_spend_in_session(
                session,
                plan=plan,
                redis_capacity_returned=False,
            )
            await session.commit()


class BudgetAdmissionCoordinator:
    """Admit one already-planned operation without a shared PostgreSQL hot lock."""

    def __init__(
        self,
        *,
        store: BudgetAdmissionStore,
        escrow: RedisBudgetEscrow,
        grant_applier: RedisBudgetGrantApplier,
        epoch_publisher: RedisBudgetRecoveryFence,
        refill_coordinator: RedisBudgetRefillCoordinator,
        refill_wait_seconds: float = 0.05,
    ) -> None:
        if refill_wait_seconds < 0 or refill_wait_seconds > 5:
            raise ValueError("refill_wait_seconds must be between zero and five seconds")
        self._store = store
        self._escrow = escrow
        self._grant_applier = grant_applier
        self._epoch_publisher = epoch_publisher
        self._refill_coordinator = refill_coordinator
        self._refill_wait_seconds = refill_wait_seconds

    async def _mark_recovery(self, plan: BudgetOperationPlan) -> None:
        # Preserve the original admission failure. Durable recovery also finds
        # expired planned/reserved operations directly from journal state.
        with suppress(Exception):
            await self._store.mark_recovery_required(plan=plan)

    async def _refill(
        self,
        *,
        plan: BudgetOperationPlan,
        namespace: BudgetRedisNamespace,
        requested_usd_by_counter: dict[str, Decimal],
        expires_at: datetime,
        lease_ttl_seconds: int,
    ) -> dict[str, int] | None:
        counter_keys = tuple(counter.spec.counter_key for counter in plan.counters)
        lease = await self._refill_coordinator.try_acquire(
            namespace=namespace,
            counter_keys=counter_keys,
            ttl_seconds=lease_ttl_seconds,
        )
        if lease is None:
            if self._refill_wait_seconds:
                await asyncio.sleep(self._refill_wait_seconds)
            # A smaller concurrent attempt (for example conversation-title
            # generation) may have won the lease and provisioned too little
            # capacity for this attempt. Once that refill has had a bounded
            # chance to finish, acquire the lease once more so this caller can
            # perform its own single PostgreSQL refill. Returning immediately
            # here would turn ordinary refill contention into a false hard
            # stop even though durable allowance remains.
            lease = await self._refill_coordinator.try_acquire(
                namespace=namespace,
                counter_keys=counter_keys,
                ttl_seconds=lease_ttl_seconds,
            )
            if lease is None:
                return None
        try:
            # A newly materialized counter has no Redis namespace yet. Publish
            # the current PostgreSQL-authorized epoch before issuing capacity;
            # otherwise the first grant is guaranteed to fail its epoch fence
            # and strand durable capacity until recovery.
            await self._epoch_publisher.publish_epoch(namespace, expires_at=expires_at)
            await self._store.mark_namespace_published(plan=plan, namespace=namespace)
            grants = await self._store.refill(
                plan=plan,
                refill_id=uuid.uuid4(),
                requested_usd_by_counter=requested_usd_by_counter,
                expires_at=expires_at,
            )
            await asyncio.gather(*(self._grant_applier.apply(namespace=namespace, grant=grant) for grant in grants))
            await self._store.mark_grants_applied(plan=plan, grants=grants)
            sequences = {grant.counter_key: grant.grant_sequence for grant in grants}
            # Legacy callers may already have a planned journal. The current
            # provider path journals only after Redis admission, so absence is
            # expected and the returned plan carries the same watermarks.
            with suppress(BudgetOperationInvariantError):
                await self._store.refresh_grant_watermarks(
                    plan=plan,
                    grant_sequence_by_counter=sequences,
                )
            return sequences
        finally:
            await self._refill_coordinator.release(lease)

    async def admit(
        self,
        *,
        plan: BudgetOperationPlan,
        namespace: BudgetRedisNamespace,
        refill_usd_by_counter: dict[str, Decimal],
        grant_expires_at: datetime,
        reservation_ttl_seconds: int,
        refill_lease_ttl_seconds: int = 3,
    ) -> BudgetOperationPlan:
        """Reserve all counters, permitting one bounded refill and one retry."""

        expected = {counter.spec.counter_key for counter in plan.counters}
        if set(refill_usd_by_counter) != expected:
            raise ValueError("Refill amounts must cover exactly the planned counters")
        refill_amounts = {key: exact_usd(value) for key, value in refill_usd_by_counter.items()}
        if any(value <= 0 for value in refill_amounts.values()):
            raise ValueError("Refill amounts must be positive")
        if reservation_ttl_seconds <= 0 or refill_lease_ttl_seconds <= 0:
            raise ValueError("Admission TTLs must be positive")

        try:
            await self._escrow.reserve(
                namespace=namespace,
                operation_id=plan.operation_id,
                counters=plan.redis_counters,
                ttl_seconds=reservation_ttl_seconds,
            )
        except (BudgetRedisCapacityDenied, BudgetRedisFenceMismatch):
            try:
                sequences = await self._refill(
                    plan=plan,
                    namespace=namespace,
                    requested_usd_by_counter=refill_amounts,
                    expires_at=grant_expires_at,
                    lease_ttl_seconds=refill_lease_ttl_seconds,
                )
                await self._escrow.reserve(
                    namespace=namespace,
                    operation_id=plan.operation_id,
                    counters=plan.redis_counters,
                    ttl_seconds=reservation_ttl_seconds,
                )
                if sequences:
                    plan = replace(
                        plan,
                        counters=tuple(
                            replace(
                                counter,
                                grant_sequence_watermark=sequences.get(
                                    counter.spec.counter_key,
                                    counter.grant_sequence_watermark,
                                ),
                            )
                            for counter in plan.counters
                        ),
                    )
            except BudgetRedisCapacityDenied as exc:
                # Legacy callers may already have a planned journal. The
                # Redis-first provider path intentionally has no row yet.
                with suppress(BudgetOperationInvariantError):
                    await self._store.mark_proven_no_spend(plan=plan)
                raise BudgetAdmissionDenied("The applicable budget has been reached") from exc
            except BudgetRedisFenceMismatch as exc:
                with suppress(BudgetOperationInvariantError):
                    await self._store.mark_proven_no_spend(plan=plan)
                raise BudgetAdmissionUnavailable("Budget admission fences are unavailable") from exc
            except (
                BudgetGrantInvariantError,
                BudgetOperationInvariantError,
                BudgetRedisGrantConflict,
                BudgetRedisOperationConflict,
                BudgetRedisUnavailable,
                SQLAlchemyError,
            ) as exc:
                await self._mark_recovery(plan)
                raise BudgetAdmissionUnavailable("Budget admission is temporarily unavailable") from exc
        except (BudgetRedisOperationConflict, BudgetRedisUnavailable) as exc:
            await self._mark_recovery(plan)
            raise BudgetAdmissionUnavailable("Budget admission is temporarily unavailable") from exc
        return plan


__all__ = [
    "BudgetAdmissionCoordinator",
    "BudgetAdmissionStore",
    "PostgresBudgetAdmissionStore",
]
