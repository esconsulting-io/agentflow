"""One provider-attempt budget lifecycle shared by every model boundary."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from typing import Any, AsyncContextManager
import uuid

import sqlalchemy as sa

from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.billing.llm_usage_writer import LlmUsageEventConflict, insert_llm_usage_event_in_session
from framework.billing.pricing import compute_cost
from framework.budget.admission import BudgetAdmissionCoordinator, PostgresBudgetAdmissionStore
from framework.budget.context import BudgetContext
from framework.budget.effective_policy import resolve_effective_budget_policy
from framework.budget.enforcement import (
    BudgetAdmissionUnavailable,
    BudgetCounterAuthorityMissing,
    BudgetCounterFence,
    BudgetCounterFenceChanged,
    BudgetOperationAuthorityRequest,
    BudgetOperationInvariantError,
    BudgetOperationPlan,
    bind_budget_operation_authority,
    insert_budget_operations_provider_ready_in_session,
    mark_budget_operation_proven_no_spend_in_session,
    mark_budget_operation_provider_rejected_no_spend_in_session,
    mark_budget_operation_recovery_required_in_session,
    mark_budget_operations_redis_reconciled_in_session,
    plan_budget_operations_from_authority_in_session,
)
from framework.budget.escrow import (
    BudgetRedisFenceMismatch,
    BudgetRedisNamespace,
    BudgetRedisOperationConflict,
    BudgetRedisUnavailable,
    RedisBudgetEscrow,
    RedisBudgetGrantApplier,
    RedisBudgetRecoveryFence,
    RedisBudgetRefillCoordinator,
    prepare_redis_counter_set,
)
from framework.budget.grant_repository import (
    begin_budget_redis_recovery_in_session,
    budget_policy_fingerprint,
    provision_budget_counters_in_session,
)
from framework.budget.grants import BudgetGrantInvariantError, exact_actual_usd
from framework.budget.identity import BudgetCounterSpec, BudgetPeriod, TenantShardIdentity, require_sha256_digest
from framework.budget.policy import exact_usd
from framework.budget.policy_store import (
    ActiveBudgetPolicy,
    BudgetPolicyNotProvisionedError,
    ensure_budget_policy_in_session,
    get_active_budget_policy_in_session,
    registered_budget_policy_default,
)
from framework.budget.resolution import BudgetAttemptDimensions, resolve_budget_counters


def maximum_provider_attempt_cost_usd(
    *,
    model_name: str,
    input_tokens: int,
    max_output_tokens: int | None,
    service_tier: str | None = None,
) -> Decimal:
    """Return a conservative finite price bound required before admission."""

    if input_tokens < 0:
        raise ValueError("input_tokens must be non-negative")
    if max_output_tokens is None or max_output_tokens < 0:
        raise BudgetAdmissionUnavailable("A finite max_output_tokens value is required for hard-stop budget admission")
    standard = compute_cost(
        model_name=model_name,
        input_tokens=input_tokens,
        output_tokens=max_output_tokens,
        service_tier=service_tier,
    )
    # Sending the whole prompt as a 1-hour cache write is the priciest shape the
    # attempt can take, and it is priced for every model: a route that publishes
    # no cache-write rate is billed at the same conservative 2x-input ceiling, so
    # skipping this scenario would reserve less than billing can charge.
    cache_write = compute_cost(
        model_name=model_name,
        input_tokens=0,
        output_tokens=max_output_tokens,
        cache_write_tokens=input_tokens,
        cache_write_ttl="1h",
        service_tier=service_tier,
    )
    maximum = exact_usd(str(max(standard["total_cost_usd"], cache_write["total_cost_usd"])))
    if maximum <= 0:
        raise BudgetAdmissionUnavailable("Provider attempt pricing did not produce a positive bound")
    return maximum


def maximum_unit_priced_attempt_cost_usd(
    *,
    billable_units_upper_bound: int,
    cost_per_unit_usd: Decimal | str | float,
) -> Decimal:
    """Return an exact finite bound for input-only or per-query APIs."""

    if billable_units_upper_bound <= 0:
        raise BudgetAdmissionUnavailable("A positive billable-unit upper bound is required")
    rate = Decimal(str(cost_per_unit_usd))
    if not rate.is_finite() or rate <= 0:
        raise BudgetAdmissionUnavailable("Provider attempt pricing did not produce a positive finite unit rate")
    maximum = exact_usd(rate * billable_units_upper_bound)
    if maximum <= 0:
        raise BudgetAdmissionUnavailable("Provider attempt pricing did not produce a positive bound")
    return maximum


@dataclass(frozen=True, slots=True)
class AdmittedBudgetAttempt:
    plan: BudgetOperationPlan
    namespace: BudgetRedisNamespace
    policy_lock_version: int
    policy_id: str
    policy_version: int
    policy_digest: str
    budget_context: BudgetContext
    dimensions: BudgetAttemptDimensions
    provider_started: bool = False


@dataclass(frozen=True, slots=True)
class BudgetSettlementOutcome:
    usage_inserted: bool
    redis_reconciled: bool


@dataclass(frozen=True, slots=True)
class BudgetSettlementWriteOutcome:
    usage_inserted: bool
    operation_settled: bool
    pricing_breach: bool


@dataclass(frozen=True, slots=True)
class _RedisReconciliationAcknowledgement:
    plan: BudgetOperationPlan
    future: asyncio.Future[bool]


class BudgetRedisReconciliationBatcher:
    """Coalesce post-Redis durable acknowledgements across concurrent attempts."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], AsyncContextManager[Any]],
        max_batch_size: int = 500,
        flush_delay_seconds: float = 0.01,
    ) -> None:
        if max_batch_size <= 0 or max_batch_size > 500:
            raise ValueError("Redis acknowledgement batch size must be between 1 and 500")
        if flush_delay_seconds < 0 or flush_delay_seconds > 0.1:
            raise ValueError("Redis acknowledgement flush delay must be between 0 and 0.1 seconds")
        self._session_factory = session_factory
        self._max_batch_size = max_batch_size
        self._flush_delay_seconds = flush_delay_seconds
        self._pending: list[_RedisReconciliationAcknowledgement] = []
        self._flush_task: asyncio.Task[None] | None = None

    async def acknowledge(self, plan: BudgetOperationPlan) -> bool:
        """Wait until this operation's Redis result is durably acknowledged."""

        loop = asyncio.get_running_loop()
        future: asyncio.Future[bool] = loop.create_future()
        self._pending.append(_RedisReconciliationAcknowledgement(plan=plan, future=future))
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(self._flush())
        return await asyncio.shield(future)

    async def _flush(self) -> None:
        if self._flush_delay_seconds:
            await asyncio.sleep(self._flush_delay_seconds)
        try:
            while self._pending:
                batch = tuple(self._pending[: self._max_batch_size])
                del self._pending[: self._max_batch_size]
                outcomes = await self._write(batch)
                for item, outcome in zip(batch, outcomes, strict=True):
                    if not item.future.done():
                        item.future.set_result(outcome)
                if self._pending:
                    await asyncio.sleep(0)
        finally:
            for item in self._pending:
                if not item.future.done():
                    item.future.set_result(False)
            self._pending.clear()
            self._flush_task = None

    async def _write(
        self,
        batch: tuple[_RedisReconciliationAcknowledgement, ...],
    ) -> tuple[bool, ...]:
        try:
            async with self._session_factory() as session:
                outcomes = await mark_budget_operations_redis_reconciled_in_session(
                    session,
                    plans=tuple(item.plan for item in batch),
                )
                await session.commit()
                return outcomes
        except Exception:  # noqa: BLE001 - a failed acknowledgement stays conservatively pending
            return (False,) * len(batch)


@dataclass(frozen=True, slots=True)
class _PendingProviderBoundary:
    attempt: AdmittedBudgetAttempt
    future: asyncio.Future[bool]


class BudgetProviderBoundaryBatcher:
    """Insert Redis-admitted attempts set-wise before network dispatch."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], AsyncContextManager[Any]],
        max_batch_size: int = 500,
        flush_delay_seconds: float = 0.001,
        worker_count: int = 4,
    ) -> None:
        if max_batch_size <= 0 or max_batch_size > 500:
            raise ValueError("Provider boundary batch size must be between 1 and 500")
        if flush_delay_seconds < 0 or flush_delay_seconds > 0.1:
            raise ValueError("Provider boundary flush delay must be between 0 and 0.1 seconds")
        if worker_count <= 0 or worker_count > 16:
            raise ValueError("Provider boundary worker count must be between 1 and 16")
        self._session_factory = session_factory
        self._max_batch_size = max_batch_size
        self._flush_delay_seconds = flush_delay_seconds
        self._pending = tuple([] for _ in range(worker_count))
        self._pending_locks = tuple(asyncio.Lock() for _ in range(worker_count))
        self._flush_tasks: list[asyncio.Task[None] | None] = [None] * worker_count
        self._next_worker = 0

    async def mark_started(self, attempt: AdmittedBudgetAttempt) -> bool:
        """Wait until this attempt is durably marked immediately before dispatch."""

        loop = asyncio.get_running_loop()
        future: asyncio.Future[bool] = loop.create_future()
        worker_index = self._next_worker
        self._next_worker = (self._next_worker + 1) % len(self._pending)
        async with self._pending_locks[worker_index]:
            self._pending[worker_index].append(_PendingProviderBoundary(attempt=attempt, future=future))
            task = self._flush_tasks[worker_index]
            if task is None or task.done():
                self._flush_tasks[worker_index] = asyncio.create_task(self._flush(worker_index))
        return await asyncio.shield(future)

    async def _flush(self, worker_index: int) -> None:
        current_task = asyncio.current_task()
        if self._flush_delay_seconds:
            await asyncio.sleep(self._flush_delay_seconds)
        try:
            async with self._session_factory() as session:
                while True:
                    async with self._pending_locks[worker_index]:
                        pending = self._pending[worker_index]
                        if not pending:
                            self._flush_tasks[worker_index] = None
                            return
                        batch = tuple(pending[: self._max_batch_size])
                        del pending[: self._max_batch_size]
                    try:
                        outcomes = await insert_budget_operations_provider_ready_in_session(
                            session,
                            attempts=tuple(
                                (item.attempt.plan, admitted_budget_attempt_snapshot(item.attempt)) for item in batch
                            ),
                        )
                        await session.commit()
                    except Exception as exc:  # noqa: BLE001 - no provider may run without this commit
                        with suppress(Exception):
                            await session.rollback()
                        for item in batch:
                            if not item.future.done():
                                item.future.set_exception(exc)
                    else:
                        for item, outcome in zip(batch, outcomes, strict=True):
                            if not item.future.done():
                                item.future.set_result(outcome)
                    await asyncio.sleep(0)
        finally:
            async with self._pending_locks[worker_index]:
                if self._flush_tasks[worker_index] is current_task:
                    for item in self._pending[worker_index]:
                        if not item.future.done():
                            item.future.set_exception(RuntimeError("Provider boundary batch stopped before commit"))
                    self._pending[worker_index].clear()
                    self._flush_tasks[worker_index] = None


@dataclass(frozen=True, slots=True)
class _PendingBudgetPlan:
    request: BudgetOperationAuthorityRequest
    future: asyncio.Future[BudgetOperationPlan]


class BudgetOperationPlanningBatcher:
    """Resolve current counter authority set-wise without writing a journal."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], AsyncContextManager[Any]],
        max_batch_size: int = 500,
        flush_delay_seconds: float = 0.001,
    ) -> None:
        if max_batch_size <= 0 or max_batch_size > 500:
            raise ValueError("Budget planning batch size must be between 1 and 500")
        if flush_delay_seconds < 0 or flush_delay_seconds > 0.1:
            raise ValueError("Budget planning flush delay must be between 0 and 0.1 seconds")
        self._session_factory = session_factory
        self._max_batch_size = max_batch_size
        self._flush_delay_seconds = flush_delay_seconds
        self._pending: list[_PendingBudgetPlan] = []
        self._flush_task: asyncio.Task[None] | None = None

    async def plan(self, request: BudgetOperationAuthorityRequest) -> BudgetOperationPlan:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[BudgetOperationPlan] = loop.create_future()
        self._pending.append(_PendingBudgetPlan(request=request, future=future))
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(self._flush())
        return await asyncio.shield(future)

    async def _flush(self) -> None:
        if self._flush_delay_seconds:
            await asyncio.sleep(self._flush_delay_seconds)
        try:
            while self._pending:
                batch = tuple(self._pending[: self._max_batch_size])
                del self._pending[: self._max_batch_size]
                try:
                    async with self._session_factory() as session:
                        plans = await plan_budget_operations_from_authority_in_session(
                            session,
                            requests=tuple(item.request for item in batch),
                            write_journal=False,
                        )
                except Exception as exc:  # noqa: BLE001 - no Redis admission follows unavailable authority
                    for item in batch:
                        if not item.future.done():
                            item.future.set_exception(exc)
                else:
                    for item, plan in zip(batch, plans, strict=True):
                        if not item.future.done():
                            item.future.set_result(plan)
                if self._pending:
                    await asyncio.sleep(0)
        finally:
            for item in self._pending:
                if not item.future.done():
                    item.future.set_exception(RuntimeError("Budget planning batch stopped before commit"))
            self._pending.clear()
            self._flush_task = None


@dataclass(frozen=True, slots=True)
class _PendingBudgetSettlement:
    attempt: AdmittedBudgetAttempt
    usage_event: LlmUsageOutboxPayload
    future: asyncio.Future[BudgetSettlementWriteOutcome]


class BudgetSettlementBatcher:
    """Commit concurrent immutable usage and operation settlements set-wise."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], AsyncContextManager[Any]],
        max_batch_size: int = 500,
        flush_delay_seconds: float = 0.01,
    ) -> None:
        if max_batch_size <= 0 or max_batch_size > 500:
            raise ValueError("Budget settlement batch size must be between 1 and 500")
        if flush_delay_seconds < 0 or flush_delay_seconds > 0.1:
            raise ValueError("Budget settlement flush delay must be between 0 and 0.1 seconds")
        self._session_factory = session_factory
        self._max_batch_size = max_batch_size
        self._flush_delay_seconds = flush_delay_seconds
        self._pending: list[_PendingBudgetSettlement] = []
        self._flush_task: asyncio.Task[None] | None = None

    async def write(
        self,
        attempt: AdmittedBudgetAttempt,
        *,
        usage_event: LlmUsageOutboxPayload,
    ) -> BudgetSettlementWriteOutcome:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[BudgetSettlementWriteOutcome] = loop.create_future()
        self._pending.append(
            _PendingBudgetSettlement(
                attempt=attempt,
                usage_event=usage_event,
                future=future,
            )
        )
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(self._flush())
        return await asyncio.shield(future)

    async def _flush(self) -> None:
        if self._flush_delay_seconds:
            await asyncio.sleep(self._flush_delay_seconds)
        try:
            while self._pending:
                batch = tuple(self._pending[: self._max_batch_size])
                del self._pending[: self._max_batch_size]
                try:
                    outcomes = await self._write_batch(batch)
                except Exception as exc:  # noqa: BLE001 - preserve the authoritative write failure
                    for item in batch:
                        if not item.future.done():
                            item.future.set_exception(exc)
                else:
                    for item, outcome in zip(batch, outcomes, strict=True):
                        if not item.future.done():
                            item.future.set_result(outcome)
                if self._pending:
                    await asyncio.sleep(0)
        finally:
            for item in self._pending:
                if not item.future.done():
                    item.future.set_exception(RuntimeError("Budget settlement batch stopped before commit"))
            self._pending.clear()
            self._flush_task = None

    async def _write_batch(
        self,
        batch: tuple[_PendingBudgetSettlement, ...],
    ) -> tuple[BudgetSettlementWriteOutcome, ...]:
        async with self._session_factory() as session:
            outcomes = await settle_budget_operations_with_usage_in_session(
                session,
                items=tuple((item.attempt.plan, item.usage_event) for item in batch),
            )
            await session.commit()
            return outcomes


_ATTEMPT_SNAPSHOT_VERSION = 1


def admitted_budget_attempt_snapshot(attempt: AdmittedBudgetAttempt) -> dict[str, Any]:
    """Serialize the immutable state needed to settle a durable attempt later."""

    return {
        "schema_version": _ATTEMPT_SNAPSHOT_VERSION,
        "plan": {
            "operation_id": str(attempt.plan.operation_id),
            "event_key": attempt.plan.event_key,
            "period_start": attempt.plan.period.period_start.isoformat(),
            "next_period_start": attempt.plan.period.next_period_start.isoformat(),
            "tenant_shard_key": attempt.plan.tenant_shard_key,
            "subject_key": attempt.plan.subject_key,
            "attribution_subject_key": attempt.plan.attribution_subject_key,
            "redis_epoch": attempt.plan.redis_epoch,
            "reservation_token": str(attempt.plan.reservation_token),
            "reservation_digest": attempt.plan.reservation_digest,
            "policy_id": attempt.plan.policy_id,
            "policy_version": attempt.plan.policy_version,
            "policy_digest": attempt.plan.policy_digest,
            "pricing_version": attempt.plan.pricing_version,
            "expires_at": attempt.plan.expires_at.isoformat() if attempt.plan.expires_at else None,
            "counters": [
                {
                    "subject_key": fence.spec.subject_key,
                    "counter_kind": fence.spec.counter_kind,
                    "dimension_set_key": fence.spec.dimension_set_key,
                    "monthly_cap_usd": str(fence.spec.monthly_cap_usd),
                    "reservation_usd": str(fence.spec.reservation_usd),
                    "dimensions": [list(item) for item in fence.spec.dimensions],
                    "counter_generation": fence.counter_generation,
                    "policy_fingerprint": fence.policy_fingerprint,
                    "grant_sequence_watermark": fence.grant_sequence_watermark,
                }
                for fence in attempt.plan.counters
            ],
        },
        "namespace": {
            "environment": attempt.namespace.shard.environment,
            "tenant_shard_key": attempt.namespace.shard.tenant_shard_key,
            "period_start": attempt.namespace.period_start.isoformat(),
            "primary_subject_key": attempt.namespace.primary_subject_key,
            "redis_epoch": attempt.namespace.redis_epoch,
        },
        "policy_lock_version": attempt.policy_lock_version,
        "policy_id": attempt.policy_id,
        "policy_version": attempt.policy_version,
        "policy_digest": attempt.policy_digest,
        "budget_context": attempt.budget_context.model_dump(mode="json", by_alias=True),
        "dimensions": attempt.dimensions.as_mapping(),
    }


def admitted_budget_attempt_from_snapshot(payload: dict[str, Any]) -> AdmittedBudgetAttempt:
    """Validate and restore a server-persisted provider-attempt snapshot."""

    from datetime import date
    import uuid

    if payload.get("schema_version") != _ATTEMPT_SNAPSHOT_VERSION:
        raise ValueError("Unsupported budget attempt snapshot version")
    plan_payload = payload.get("plan")
    namespace_payload = payload.get("namespace")
    if not isinstance(plan_payload, dict) or not isinstance(namespace_payload, dict):
        raise ValueError("Budget attempt snapshot is missing plan or namespace")
    counter_payloads = plan_payload.get("counters")
    if not isinstance(counter_payloads, list) or not counter_payloads:
        raise ValueError("Budget attempt snapshot must contain counters")
    counters = tuple(
        BudgetCounterFence(
            spec=BudgetCounterSpec(
                subject_key=str(counter["subject_key"]),
                counter_kind=str(counter["counter_kind"]),
                dimension_set_key=str(counter["dimension_set_key"]),
                monthly_cap_usd=Decimal(str(counter["monthly_cap_usd"])),
                reservation_usd=Decimal(str(counter["reservation_usd"])),
                dimensions=tuple((str(item[0]), str(item[1])) for item in counter.get("dimensions", [])),
            ),
            counter_generation=int(counter["counter_generation"]),
            policy_fingerprint=str(counter["policy_fingerprint"]),
            grant_sequence_watermark=int(counter["grant_sequence_watermark"]),
        )
        for counter in counter_payloads
        if isinstance(counter, dict)
    )
    if len(counters) != len(counter_payloads):
        raise ValueError("Budget attempt snapshot contains an invalid counter")
    period = BudgetPeriod(
        period_start=date.fromisoformat(str(plan_payload["period_start"])),
        next_period_start=date.fromisoformat(str(plan_payload["next_period_start"])),
    )
    shard = TenantShardIdentity(
        environment=str(namespace_payload["environment"]),
        tenant_shard_key=str(namespace_payload["tenant_shard_key"]),
    )
    plan = BudgetOperationPlan(
        operation_id=uuid.UUID(str(plan_payload["operation_id"])),
        event_key=str(plan_payload["event_key"]),
        period=period,
        tenant_shard_key=str(plan_payload["tenant_shard_key"]),
        subject_key=str(plan_payload["subject_key"]),
        attribution_subject_key=str(plan_payload["attribution_subject_key"]),
        redis_epoch=int(plan_payload["redis_epoch"]),
        reservation_token=uuid.UUID(str(plan_payload["reservation_token"])),
        reservation_digest=str(plan_payload["reservation_digest"]),
        counters=counters,
        policy_id=str(plan_payload.get("policy_id", payload["policy_id"])),
        policy_version=int(plan_payload.get("policy_version", payload["policy_version"])),
        policy_digest=str(plan_payload.get("policy_digest", payload["policy_digest"])),
        pricing_version=str(plan_payload.get("pricing_version", "legacy")),
        expires_at=(
            datetime.fromisoformat(str(plan_payload["expires_at"]))
            if plan_payload.get("expires_at") is not None
            else None
        ),
    )
    if not plan.event_key or plan.event_key != plan.event_key.strip() or plan.redis_epoch <= 0:
        raise ValueError("Budget attempt snapshot plan identity is invalid")
    for field_name, value in (
        ("tenant_shard_key", plan.tenant_shard_key),
        ("subject_key", plan.subject_key),
        ("attribution_subject_key", plan.attribution_subject_key),
        ("reservation_digest", plan.reservation_digest),
        ("policy_digest", str(payload["policy_digest"])),
    ):
        require_sha256_digest(value, field_name=field_name)
    ordered_redis_counters, expected_reservation_digest = prepare_redis_counter_set(plan.redis_counters)
    if plan.redis_counters != ordered_redis_counters or plan.reservation_digest != expected_reservation_digest:
        raise ValueError("Budget attempt snapshot counter set does not match its reservation digest")
    namespace = BudgetRedisNamespace(
        shard=shard,
        period_start=date.fromisoformat(str(namespace_payload["period_start"])),
        primary_subject_key=str(namespace_payload["primary_subject_key"]),
        redis_epoch=int(namespace_payload["redis_epoch"]),
    )
    if (
        plan.tenant_shard_key != shard.tenant_shard_key
        or plan.period.period_start != namespace.period_start
        or plan.subject_key != namespace.primary_subject_key
        or plan.redis_epoch != namespace.redis_epoch
    ):
        raise ValueError("Budget attempt snapshot namespace does not match its durable plan")
    dimensions_payload = payload.get("dimensions")
    if not isinstance(dimensions_payload, dict):
        raise ValueError("Budget attempt snapshot dimensions are invalid")
    policy_lock_version = int(payload["policy_lock_version"])
    policy_version = int(payload["policy_version"])
    policy_id = str(payload["policy_id"])
    if policy_lock_version <= 0 or policy_version <= 0 or not policy_id or policy_id != policy_id.strip():
        raise ValueError("Budget attempt snapshot policy identity is invalid")
    return AdmittedBudgetAttempt(
        plan=plan,
        namespace=namespace,
        policy_lock_version=policy_lock_version,
        policy_id=policy_id,
        policy_version=policy_version,
        policy_digest=str(payload["policy_digest"]),
        budget_context=BudgetContext.model_validate(payload.get("budget_context")),
        dimensions=BudgetAttemptDimensions(**dimensions_payload),
    )


async def persist_admitted_budget_attempt_snapshot_in_session(
    session: Any,
    attempt: AdmittedBudgetAttempt,
) -> None:
    """Bind immutable recovery state to its planned journal operation."""

    result = await session.execute(
        sa.text(
            """
            UPDATE budget_operations
            SET attempt_snapshot = CAST(:attempt_snapshot AS jsonb),
                updated_at = now()
            WHERE period_start = :period_start
              AND operation_id = :operation_id
              AND state = 'planned'
              AND attempt_snapshot IS NULL
            """
        ),
        {
            "period_start": attempt.plan.period.period_start,
            "operation_id": attempt.plan.operation_id,
            "attempt_snapshot": json.dumps(
                admitted_budget_attempt_snapshot(attempt),
                separators=(",", ":"),
                sort_keys=True,
            ),
        },
    )
    if (result.rowcount or 0) != 1:
        raise BudgetAdmissionUnavailable("Budget attempt recovery snapshot could not be persisted")


async def load_admitted_budget_attempts_in_session(
    session: Any,
    references: list[dict[str, Any]],
) -> tuple[AdmittedBudgetAttempt, ...]:
    """Load an ordered set of compact operation references in one query."""

    if not references:
        raise ValueError("Budget attempt references are required")
    normalized = [
        {
            "ordinal": ordinal,
            "period_start": str(reference["period_start"]),
            "operation_id": str(reference["operation_id"]),
        }
        for ordinal, reference in enumerate(references)
    ]
    rows = (
        (
            await session.execute(
                sa.text(
                    """
                WITH requested AS (
                    SELECT *
                    FROM jsonb_to_recordset(CAST(:references AS jsonb)) AS item(
                        ordinal integer, period_start date, operation_id uuid
                    )
                )
                SELECT requested.ordinal, operation.attempt_snapshot
                FROM requested
                JOIN budget_operations operation
                  ON operation.period_start = requested.period_start
                 AND operation.operation_id = requested.operation_id
                WHERE operation.attempt_snapshot IS NOT NULL
                ORDER BY requested.ordinal
                """
                ),
                {"references": json.dumps(normalized, separators=(",", ":"))},
            )
        )
        .mappings()
        .all()
    )
    if len(rows) != len(references) or [int(row["ordinal"]) for row in rows] != list(range(len(references))):
        raise BudgetAdmissionUnavailable("Budget attempt recovery references are incomplete")
    return tuple(admitted_budget_attempt_from_snapshot(dict(row["attempt_snapshot"])) for row in rows)


def _usage_event_for_attempt(
    attempt: AdmittedBudgetAttempt,
    usage_event: LlmUsageOutboxPayload,
) -> LlmUsageOutboxPayload:
    if usage_event.usage_event_key != attempt.plan.event_key:
        raise ValueError("Usage event key must equal the admitted provider-attempt key")
    context = attempt.budget_context
    subject = context.funder_subject
    attribution = context.effective_attribution_subject
    return replace(
        usage_event,
        budget_provider=context.provider,
        budget_subject_type=subject.subject_type,
        budget_subject_id=subject.subject_id,
        budget_subject_key=attempt.plan.subject_key,
        attribution_provider=attribution.provider,
        attribution_subject_type=attribution.subject_type,
        attribution_subject_id=attribution.subject_id,
        attribution_subject_key=attempt.plan.attribution_subject_key,
        budget_period_start=attempt.plan.period.period_start.isoformat(),
        budget_policy_id=attempt.policy_id,
        budget_policy_version=attempt.policy_version,
        budget_policy_digest=attempt.policy_digest,
        budget_operation_id=str(attempt.plan.operation_id),
        budget_reporting_lineage=[
            lineage.model_dump(mode="json", by_alias=True) for lineage in context.reporting_lineage
        ],
        budget_context_snapshot=context.model_dump(mode="json", by_alias=True),
        requested_model_name=usage_event.requested_model_name or attempt.dimensions.requested_model,
        resolved_model_name=usage_event.resolved_model_name or attempt.dimensions.resolved_model,
        served_model_name=usage_event.served_model_name or usage_event.model_name,
        operation_name=attempt.dimensions.operation,
        service_tier=attempt.dimensions.service_tier,
    )


_USAGE_JSON_COLUMNS = {
    "billable_line_items",
    "metadata",
    "price_snapshot",
    "pricing_basis",
    "budget_reporting_lineage",
    "budget_context_snapshot",
}


def _usage_projection_for_json(usage_event: LlmUsageOutboxPayload) -> dict[str, Any]:
    projection = usage_event.sql_bind_projection()
    for column in _USAGE_JSON_COLUMNS:
        value = projection.get(column)
        if isinstance(value, str):
            projection[column] = json.loads(value)
    return projection


async def settle_budget_operations_with_usage_in_session(
    session: Any,
    *,
    items: tuple[tuple[BudgetOperationPlan, LlmUsageOutboxPayload], ...],
) -> tuple[BudgetSettlementWriteOutcome, ...]:
    """Insert usage and settle a bounded operation batch in one transaction statement."""

    if not items or len(items) > 500:
        raise ValueError("Budget settlement requires 1..500 operations")
    identities = tuple((plan.period.period_start, plan.operation_id) for plan, _usage in items)
    if len(set(identities)) != len(identities):
        raise ValueError("Budget settlement operations must be unique")
    projections = tuple(_usage_projection_for_json(usage) for _plan, usage in items)
    columns: list[str] = []
    for projection in projections:
        for column in projection:
            if not column.isidentifier():
                raise ValueError("Usage projection contains an invalid column")
            if column not in columns:
                columns.append(column)
    if "usage_event_key" not in columns:
        raise ValueError("Budget settlement usage events require an idempotency key")
    requested: list[dict[str, Any]] = []
    for ordinal, ((plan, usage_event), projection) in enumerate(zip(items, projections, strict=True)):
        actual = exact_actual_usd(usage_event.total_cost_usd)
        if usage_event.usage_event_key != plan.event_key:
            raise ValueError("Usage event key must equal its budget operation event key")
        requested.append(
            {
                "ordinal": ordinal,
                "period_start": plan.period.period_start.isoformat(),
                "operation_id": str(plan.operation_id),
                "counter_count": len(plan.counters),
                "actual_cost_usd": format(actual, "f"),
                "usage": projection,
            }
        )
    insert_columns = ", ".join(columns)
    usage_select = ", ".join(
        "COALESCE(usage_rows.created_at, now())" if column == "created_at" else f"usage_rows.{column}"
        for column in columns
    )
    rows = (
        (
            await session.execute(
                sa.text(
                    f"""
                WITH requested AS MATERIALIZED (
                    SELECT *
                    FROM jsonb_to_recordset(CAST(:requested AS jsonb)) AS item(
                        ordinal integer,
                        period_start date,
                        operation_id uuid,
                        counter_count integer,
                        actual_cost_usd numeric,
                        usage jsonb
                    )
                ), usage_rows AS MATERIALIZED (
                    SELECT requested.ordinal, populated.*
                    FROM requested
                    CROSS JOIN LATERAL jsonb_populate_record(
                        NULL::llm_usage_events,
                        requested.usage
                    ) AS populated
                ), inserted_usage AS (
                    INSERT INTO llm_usage_events ({insert_columns})
                    SELECT {usage_select}
                    FROM usage_rows
                    ORDER BY usage_rows.ordinal
                    ON CONFLICT (usage_event_key) WHERE usage_event_key IS NOT NULL DO NOTHING
                    RETURNING usage_event_key, budget_period_start,
                              budget_operation_id, total_cost_usd
                ), usage_status AS MATERIALIZED (
                    SELECT requested.*,
                           inserted_usage.usage_event_key IS NOT NULL AS usage_inserted,
                           COALESCE(
                               inserted_usage.usage_event_key IS NOT NULL
                               OR (
                                   existing.budget_period_start = requested.period_start
                                   AND existing.budget_operation_id = requested.operation_id
                                   AND existing.total_cost_usd = requested.actual_cost_usd
                                   AND existing.usage_event_digest = requested.usage->>'usage_event_digest'
                                   AND existing.charge_digest IS NOT DISTINCT FROM requested.usage->>'charge_digest'
                                   AND existing.installation_id IS NOT DISTINCT FROM requested.usage->>'installation_id'
                                   AND existing.billing_scope_id IS NOT DISTINCT FROM
                                       requested.usage->>'billing_scope_id'
                                   AND existing.credential_version_id IS NOT DISTINCT FROM
                                       requested.usage->>'credential_version_id'
                                   AND existing.rate_card_id IS NOT DISTINCT FROM requested.usage->>'rate_card_id'
                               ),
                               FALSE
                           ) AS usage_valid
                    FROM requested
                    LEFT JOIN inserted_usage
                      ON inserted_usage.usage_event_key = requested.usage->>'usage_event_key'
                    LEFT JOIN llm_usage_events existing
                      ON existing.usage_event_key = requested.usage->>'usage_event_key'
                ), selected AS MATERIALIZED (
                    SELECT usage_status.*, operation.state
                    FROM usage_status
                    JOIN budget_operations operation
                      ON operation.period_start = usage_status.period_start
                     AND operation.operation_id = usage_status.operation_id
                    WHERE usage_status.usage_valid
                    ORDER BY usage_status.period_start, usage_status.operation_id
                    FOR UPDATE OF operation
                ), allocations AS MATERIALIZED (
                    SELECT selected.ordinal, selected.period_start, selected.operation_id,
                           selected.actual_cost_usd, selected.counter_count,
                           allocation.counter_key, allocation.counter_generation,
                           allocation.redis_epoch, allocation.reserved_cost_usd
                    FROM selected
                    JOIN budget_operation_counters allocation
                      ON allocation.period_start = selected.period_start
                     AND allocation.operation_id = selected.operation_id
                    WHERE selected.state IN ('reserved', 'recovery_required')
                    ORDER BY selected.period_start, selected.operation_id, allocation.counter_key
                    FOR UPDATE OF allocation
                ), updated_allocations AS (
                    UPDATE budget_operation_counters allocation
                    SET actual_cost_usd = source.actual_cost_usd
                    FROM allocations source
                    WHERE allocation.period_start = source.period_start
                      AND allocation.operation_id = source.operation_id
                      AND allocation.counter_key = source.counter_key
                    RETURNING allocation.period_start, allocation.operation_id,
                              allocation.counter_key
                ), inserted_events AS (
                    INSERT INTO budget_counter_events (
                        period_start, operation_id, counter_key, redis_epoch,
                        counter_generation, event_kind, reserved_cost_usd,
                        actual_cost_usd, redis_capacity_returned
                    )
                    SELECT allocation.period_start, allocation.operation_id,
                           allocation.counter_key, allocation.redis_epoch,
                           allocation.counter_generation, 'settled',
                           allocation.reserved_cost_usd, allocation.actual_cost_usd, FALSE
                    FROM allocations allocation
                    ON CONFLICT (period_start, operation_id, counter_key, event_kind) DO NOTHING
                    RETURNING period_start, operation_id, counter_key
                ), updated_operations AS (
                    UPDATE budget_operations operation
                    SET state = 'settled', outcome_certainty = 'billable',
                        actual_cost_usd = selected.actual_cost_usd,
                        actual_over_reserve = EXISTS (
                            SELECT 1 FROM allocations allocation
                            WHERE allocation.period_start = selected.period_start
                              AND allocation.operation_id = selected.operation_id
                              AND selected.actual_cost_usd > allocation.reserved_cost_usd
                        ),
                        settled_at = now(), updated_at = now()
                    FROM selected
                    WHERE operation.period_start = selected.period_start
                      AND operation.operation_id = selected.operation_id
                      AND selected.state IN ('reserved', 'recovery_required')
                      AND (
                          SELECT count(*) FROM allocations allocation
                          WHERE allocation.period_start = selected.period_start
                            AND allocation.operation_id = selected.operation_id
                      ) = selected.counter_count
                      AND (
                          SELECT count(*) FROM updated_allocations updated
                          WHERE updated.period_start = selected.period_start
                            AND updated.operation_id = selected.operation_id
                      ) = selected.counter_count
                      AND (
                          SELECT count(*) FROM inserted_events event
                          WHERE event.period_start = selected.period_start
                            AND event.operation_id = selected.operation_id
                      ) = selected.counter_count
                    RETURNING operation.period_start, operation.operation_id
                ), breached_counters AS MATERIALIZED (
                    SELECT DISTINCT allocation.period_start, allocation.counter_key
                    FROM allocations allocation
                    WHERE allocation.actual_cost_usd > allocation.reserved_cost_usd
                ), breached_balances AS (
                    UPDATE budget_monthly_balances balance
                    SET over_limit = TRUE,
                        version = version + 1,
                        updated_at = now()
                    FROM breached_counters breached
                    WHERE balance.period_start = breached.period_start
                      AND balance.counter_key = breached.counter_key
                    RETURNING balance.period_start, balance.counter_key
                )
                SELECT requested.ordinal, usage_status.usage_inserted,
                       usage_status.usage_valid, selected.state AS prior_state,
                       COALESCE((
                           SELECT count(*) FROM allocations allocation
                           WHERE allocation.period_start = requested.period_start
                             AND allocation.operation_id = requested.operation_id
                       ), 0) AS allocation_count,
                       COALESCE((
                           SELECT count(*) FROM inserted_events event
                           WHERE event.period_start = requested.period_start
                             AND event.operation_id = requested.operation_id
                       ), 0) AS inserted_event_count,
                       EXISTS (
                           SELECT 1 FROM updated_operations updated
                           WHERE updated.period_start = requested.period_start
                             AND updated.operation_id = requested.operation_id
                       ) AS operation_updated,
                       EXISTS (
                           SELECT 1 FROM allocations allocation
                           WHERE allocation.period_start = requested.period_start
                             AND allocation.operation_id = requested.operation_id
                             AND allocation.actual_cost_usd > allocation.reserved_cost_usd
                       ) AS pricing_breach,
                       (SELECT count(*) FROM breached_counters) AS breach_counter_count,
                       (SELECT count(*) FROM breached_balances) AS breached_balance_count
                FROM requested
                JOIN usage_status ON usage_status.ordinal = requested.ordinal
                LEFT JOIN selected ON selected.ordinal = requested.ordinal
                ORDER BY requested.ordinal
                """
                ),
                {"requested": json.dumps(requested, separators=(",", ":"), default=str)},
            )
        )
        .mappings()
        .all()
    )
    if len(rows) != len(items) or [int(row["ordinal"]) for row in rows] != list(range(len(items))):
        raise BudgetOperationInvariantError("Budget settlement batch is incomplete")
    if rows and int(rows[0]["breach_counter_count"]) != int(rows[0]["breached_balance_count"]):
        raise BudgetOperationInvariantError("Pricing-breach hard stop is incomplete")
    outcomes: list[BudgetSettlementWriteOutcome] = []
    for row, (plan, usage_event) in zip(rows, items, strict=True):
        if not row["usage_valid"]:
            raise LlmUsageEventConflict(
                f"usage_event_key {usage_event.usage_event_key!r} is already bound to another outcome"
            )
        if row["prior_state"] == "settled":
            outcomes.append(
                BudgetSettlementWriteOutcome(
                    usage_inserted=bool(row["usage_inserted"]),
                    operation_settled=False,
                    pricing_breach=bool(row["pricing_breach"]),
                )
            )
            continue
        if (
            not row["operation_updated"]
            or int(row["allocation_count"]) != len(plan.counters)
            or int(row["inserted_event_count"]) != len(plan.counters)
        ):
            raise BudgetOperationInvariantError("Budget operation settlement is incomplete")
        outcomes.append(
            BudgetSettlementWriteOutcome(
                usage_inserted=bool(row["usage_inserted"]),
                operation_settled=True,
                pricing_breach=bool(row["pricing_breach"]),
            )
        )
    return tuple(outcomes)


# A refill may claim at most this share of a counter's cap. Grants are capacity
# lent to Redis so admission can decide without a PostgreSQL round trip, and
# lent capacity counts as authorized because Redis may hand it out at any
# moment. Sizing a refill purely as a multiple of one reservation is fine when
# the cap is large relative to a single call, but on a small cap that request
# exceeds the whole budget, PostgreSQL clamps it to the remaining headroom, and
# the pool reads as fully used while almost nothing has been spent.
_MAX_REFILL_SHARE_OF_CAP = Decimal("0.25")


def _refill_request_usd(
    *,
    reservation_usd: Decimal,
    monthly_cap_usd: Decimal,
    refill_multiple: int,
) -> Decimal:
    """Size one refill so a small cap is not lent out in a single block.

    Never returns less than one reservation: a counter whose cap still admits a
    call must be able to fund it, even when that call is a large share of the
    cap.
    """

    batched = exact_usd(reservation_usd * refill_multiple)
    share = exact_usd(monthly_cap_usd * _MAX_REFILL_SHARE_OF_CAP)
    return min(batched, max(share, exact_usd(reservation_usd)))


class ProviderAttemptBudgetManager:
    """Coordinate the canonical journal, bounded refill, and Redis escrow."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], AsyncContextManager[Any]],
        shard: TenantShardIdentity,
        redis_client: Any,
        refill_multiple: int = 32,
        planning_batcher: BudgetOperationPlanningBatcher | None = None,
        provider_boundary_batcher: BudgetProviderBoundaryBatcher | None = None,
        reconciliation_batcher: BudgetRedisReconciliationBatcher | None = None,
        settlement_batcher: BudgetSettlementBatcher | None = None,
    ) -> None:
        if refill_multiple <= 0:
            raise ValueError("refill_multiple must be positive")
        self._session_factory = session_factory
        self._shard = shard
        self._escrow = RedisBudgetEscrow(redis_client)
        self._coordinator = BudgetAdmissionCoordinator(
            store=PostgresBudgetAdmissionStore(session_factory, shard=shard),
            escrow=self._escrow,
            grant_applier=RedisBudgetGrantApplier(redis_client),
            epoch_publisher=RedisBudgetRecoveryFence(redis_client),
            refill_coordinator=RedisBudgetRefillCoordinator(redis_client),
        )
        self._refill_multiple = refill_multiple
        self._planning_batcher = planning_batcher or BudgetOperationPlanningBatcher(session_factory=session_factory)
        self._policy_cache: dict[str, ActiveBudgetPolicy] = {}
        self._authority_cache: dict[tuple[Any, ...], BudgetOperationPlan] = {}
        self._policy_cache_lock = asyncio.Lock()
        self._provision_lock = asyncio.Lock()
        self._provider_boundary_batcher = provider_boundary_batcher or BudgetProviderBoundaryBatcher(
            session_factory=session_factory
        )
        self._reconciliation_batcher = reconciliation_batcher or BudgetRedisReconciliationBatcher(
            session_factory=session_factory
        )
        self._settlement_batcher = settlement_batcher or BudgetSettlementBatcher(session_factory=session_factory)

    async def prepare(
        self,
        *,
        event_key: str,
        budget_context: BudgetContext,
        reservation_usd: Decimal,
        attempt_dimensions: BudgetAttemptDimensions,
        pricing_version: str,
        now: datetime | None = None,
        reservation_ttl_seconds: int = 3600,
        grant_retention_days: int = 70,
        provider_maximum: int = 16,
        _authority_retry: bool = True,
        _operation_id: uuid.UUID | None = None,
    ) -> AdmittedBudgetAttempt:
        """Resolve authority and reserve atomically without holding a DB transaction."""

        instant = now or datetime.now(timezone.utc)
        if instant.tzinfo is None or instant.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        reservation = exact_usd(reservation_usd)
        if reservation <= 0:
            raise ValueError("reservation_usd must be positive")
        if reservation_ttl_seconds <= 0 or grant_retention_days <= 0:
            raise ValueError("Budget retention values must be positive")
        period = BudgetPeriod.from_instant(instant)
        operation_expires_at = instant + timedelta(seconds=reservation_ttl_seconds)
        grant_expires_at = instant + timedelta(days=grant_retention_days)

        try:
            policy = await self._active_policy(budget_context.policy_template_id)
            effective_policy, specs, policy_fingerprint_by_counter = self._resolve_policy_counters(
                policy=policy,
                budget_context=budget_context,
                reservation=reservation,
                attempt_dimensions=attempt_dimensions,
                provider_maximum=provider_maximum,
            )
            request = BudgetOperationAuthorityRequest(
                event_key=event_key,
                period=period,
                shard=self._shard,
                budget_context=budget_context,
                counter_specs=specs,
                policy_fingerprint_by_counter=policy_fingerprint_by_counter,
                policy_id=policy.policy_id,
                policy_version=effective_policy.template_version,
                policy_digest=effective_policy.digest,
                pricing_version=pricing_version,
                expires_at=operation_expires_at,
                operation_id=_operation_id,
            )
            authority_key = self._authority_cache_key(request)
            cached_authority = self._authority_cache.get(authority_key)
            try:
                if cached_authority is None:
                    plan = await self._planning_batcher.plan(request)
                    if len(self._authority_cache) >= 1024:
                        self._authority_cache.pop(next(iter(self._authority_cache)))
                    self._authority_cache[authority_key] = plan
                else:
                    plan = bind_budget_operation_authority(cached_authority, request)
            except BudgetCounterAuthorityMissing:
                async with self._provision_lock:
                    self._policy_cache.pop(budget_context.policy_template_id, None)
                    self._authority_cache.pop(authority_key, None)
                    policy = await self._active_policy(budget_context.policy_template_id)
                    effective_policy, specs, policy_fingerprint_by_counter = self._resolve_policy_counters(
                        policy=policy,
                        budget_context=budget_context,
                        reservation=reservation,
                        attempt_dimensions=attempt_dimensions,
                        provider_maximum=provider_maximum,
                    )
                    request = replace(
                        request,
                        counter_specs=specs,
                        policy_fingerprint_by_counter=policy_fingerprint_by_counter,
                        policy_version=effective_policy.template_version,
                        policy_digest=effective_policy.digest,
                    )
                    authority_key = self._authority_cache_key(request)
                    try:
                        plan = await self._planning_batcher.plan(request)
                        self._authority_cache[authority_key] = plan
                    except BudgetCounterAuthorityMissing:
                        async with self._session_factory() as session:
                            await provision_budget_counters_in_session(
                                session,
                                period_start=period.period_start,
                                budget_context=budget_context,
                                counter_specs=specs,
                                policy_id=policy.policy_id,
                                policy_version=effective_policy.template_version,
                                policy_digest=effective_policy.digest,
                            )
                            await session.commit()
                        plan = await self._planning_batcher.plan(request)
                        self._authority_cache[authority_key] = plan
            namespace = BudgetRedisNamespace(
                shard=self._shard,
                period_start=period.period_start,
                primary_subject_key=plan.subject_key,
                redis_epoch=plan.redis_epoch,
            )
            admitted = AdmittedBudgetAttempt(
                plan=plan,
                namespace=namespace,
                policy_lock_version=policy.lock_version,
                policy_id=policy.policy_id,
                policy_version=effective_policy.template_version,
                policy_digest=effective_policy.digest,
                budget_context=budget_context,
                dimensions=attempt_dimensions,
            )
        except (BudgetGrantInvariantError, BudgetPolicyNotProvisionedError) as exc:
            raise BudgetAdmissionUnavailable("Budget policy authority is unavailable") from exc

        try:
            admitted_plan = await self._coordinator.admit(
                plan=plan,
                namespace=namespace,
                refill_usd_by_counter={
                    counter.spec.counter_key: _refill_request_usd(
                        reservation_usd=counter.spec.reservation_usd,
                        monthly_cap_usd=counter.spec.monthly_cap_usd,
                        refill_multiple=self._refill_multiple,
                    )
                    for counter in plan.counters
                },
                grant_expires_at=grant_expires_at,
                reservation_ttl_seconds=reservation_ttl_seconds,
            )
        except BudgetAdmissionUnavailable:
            self._authority_cache.pop(authority_key, None)
            self._policy_cache.pop(budget_context.policy_template_id, None)
            if not _authority_retry:
                raise
            return await self.prepare(
                event_key=event_key,
                budget_context=budget_context,
                reservation_usd=reservation,
                attempt_dimensions=attempt_dimensions,
                pricing_version=pricing_version,
                now=instant,
                reservation_ttl_seconds=reservation_ttl_seconds,
                grant_retention_days=grant_retention_days,
                provider_maximum=provider_maximum,
                _authority_retry=False,
                _operation_id=_operation_id,
            )
        if admitted_plan is not plan:
            admitted = replace(admitted, plan=admitted_plan)
        return admitted

    @staticmethod
    def _authority_cache_key(request: BudgetOperationAuthorityRequest) -> tuple[Any, ...]:
        return (
            request.period.period_start,
            request.shard.tenant_shard_key,
            request.policy_id,
            request.policy_version,
            request.policy_digest,
            tuple(
                (
                    spec.counter_key,
                    spec.reservation_usd,
                    request.policy_fingerprint_by_counter[spec.counter_key],
                )
                for spec in request.counter_specs
            ),
        )

    async def prepare_for_provider(
        self,
        *,
        event_key: str,
        budget_context: BudgetContext,
        reservation_usd: Decimal,
        attempt_dimensions: BudgetAttemptDimensions,
        pricing_version: str,
        now: datetime | None = None,
        reservation_ttl_seconds: int = 3600,
        grant_retention_days: int = 70,
        provider_maximum: int = 16,
        _fence_retry: bool = True,
        _operation_id: uuid.UUID | None = None,
    ) -> AdmittedBudgetAttempt:
        """Reserve Redis, then commit one provider-ready PostgreSQL journal."""

        admitted = await self.prepare(
            event_key=event_key,
            budget_context=budget_context,
            reservation_usd=reservation_usd,
            attempt_dimensions=attempt_dimensions,
            pricing_version=pricing_version,
            now=now,
            reservation_ttl_seconds=reservation_ttl_seconds,
            grant_retention_days=grant_retention_days,
            provider_maximum=provider_maximum,
            _operation_id=_operation_id,
        )
        try:
            await self.mark_provider_started(admitted)
        except BudgetCounterFenceChanged:
            # No provider I/O has occurred. Return the old reservation before
            # discarding cached policy/authority and retry exactly once against
            # the now-current durable fences.
            await self.abort_before_provider(admitted)
            self._authority_cache.clear()
            self._policy_cache.pop(budget_context.policy_template_id, None)
            if not _fence_retry:
                raise
            return await self.prepare_for_provider(
                event_key=event_key,
                budget_context=budget_context,
                reservation_usd=reservation_usd,
                attempt_dimensions=attempt_dimensions,
                pricing_version=pricing_version,
                now=now,
                reservation_ttl_seconds=reservation_ttl_seconds,
                grant_retention_days=grant_retention_days,
                provider_maximum=provider_maximum,
                _fence_retry=False,
                _operation_id=uuid.uuid4(),
            )
        except Exception:
            # No provider I/O has occurred. Return escrow when it can be proven;
            # otherwise Redis remains conservatively debited for recovery.
            with suppress(BudgetAdmissionUnavailable):
                await self.abort_before_provider(admitted)
            raise
        return replace(admitted, provider_started=True)

    async def _active_policy(self, policy_id: str) -> ActiveBudgetPolicy:
        cached = self._policy_cache.get(policy_id)
        if cached is not None:
            return cached
        async with self._policy_cache_lock:
            cached = self._policy_cache.get(policy_id)
            if cached is not None:
                return cached
            async with self._session_factory() as session:
                try:
                    policy = await get_active_budget_policy_in_session(session, policy_id=policy_id)
                except BudgetPolicyNotProvisionedError:
                    policy = await ensure_budget_policy_in_session(
                        session,
                        policy_id=policy_id,
                        default_document=registered_budget_policy_default(policy_id),
                    )
                    await session.commit()
            self._policy_cache[policy_id] = policy
            return policy

    @staticmethod
    def _resolve_policy_counters(
        *,
        policy: ActiveBudgetPolicy,
        budget_context: BudgetContext,
        reservation: Decimal,
        attempt_dimensions: BudgetAttemptDimensions,
        provider_maximum: int,
    ) -> tuple[Any, tuple[BudgetCounterSpec, ...], dict[str, str]]:
        effective_policy = resolve_effective_budget_policy(
            budget_context=budget_context,
            active_template=policy,
        )
        specs = resolve_budget_counters(
            budget_context=budget_context,
            policy=effective_policy.document,
            reservation_usd=reservation,
            attempt_dimensions=attempt_dimensions,
            provider_maximum=provider_maximum,
        )
        fingerprints = {
            spec.counter_key: budget_policy_fingerprint(
                policy_id=policy.policy_id,
                policy_version=effective_policy.template_version,
                policy_digest=effective_policy.digest,
                spec=spec,
            )
            for spec in specs
        }
        return effective_policy, specs, fingerprints

    async def mark_provider_started(self, attempt: AdmittedBudgetAttempt) -> None:
        """Commit the irreversible boundary immediately before network I/O."""

        if getattr(attempt, "provider_started", False):
            return
        await self._provider_boundary_batcher.mark_started(attempt)

    async def settle(
        self,
        attempt: AdmittedBudgetAttempt,
        *,
        usage_event: LlmUsageOutboxPayload,
        reconciliation_ttl_seconds: int = 3600,
    ) -> BudgetSettlementOutcome:
        """Commit usage and settlement together, then return unused Redis escrow."""

        enriched_usage = _usage_event_for_attempt(attempt, usage_event)
        actual = exact_actual_usd(enriched_usage.total_cost_usd)
        write_outcome = await self._settlement_batcher.write(
            attempt,
            usage_event=enriched_usage,
        )
        usage_inserted = write_outcome.usage_inserted

        budget_actual = exact_usd(actual)
        returns = {
            counter.spec.counter_key: exact_usd(max(counter.spec.reservation_usd - budget_actual, Decimal("0")))
            for counter in attempt.plan.counters
        }
        pricing_breach = write_outcome.pricing_breach
        try:
            if pricing_breach:
                await self._escrow.block_counters(
                    namespace=attempt.namespace,
                    counters=attempt.plan.redis_counters,
                    ttl_seconds=reconciliation_ttl_seconds,
                )
            await self._escrow.reconcile(
                namespace=attempt.namespace,
                operation_id=attempt.plan.operation_id,
                counters=attempt.plan.redis_counters,
                return_usd_by_counter=returns,
                ttl_seconds=reconciliation_ttl_seconds,
            )
        except (
            BudgetRedisFenceMismatch,
            BudgetRedisOperationConflict,
            BudgetRedisUnavailable,
        ):
            if pricing_breach:
                async with self._session_factory() as session:
                    await begin_budget_redis_recovery_in_session(session)
                    await session.commit()
            return BudgetSettlementOutcome(
                usage_inserted=usage_inserted,
                redis_reconciled=False,
            )
        acknowledged = await self._reconciliation_batcher.acknowledge(attempt.plan)
        return BudgetSettlementOutcome(
            usage_inserted=usage_inserted,
            redis_reconciled=acknowledged,
        )

    async def record_uncertain_outcome(
        self,
        attempt: AdmittedBudgetAttempt,
        *,
        usage_event: LlmUsageOutboxPayload,
    ) -> bool:
        """Record a failed/unknown provider outcome without releasing escrow."""

        enriched_usage = _usage_event_for_attempt(attempt, usage_event)
        async with self._session_factory() as session:
            usage_inserted = await insert_llm_usage_event_in_session(session, enriched_usage)
            await mark_budget_operation_recovery_required_in_session(session, plan=attempt.plan)
            await session.commit()
        return usage_inserted

    async def record_provider_rejected_no_spend(
        self,
        attempt: AdmittedBudgetAttempt,
        *,
        usage_event: LlmUsageOutboxPayload,
    ) -> bool:
        """Record a definitive provider rejection and return its Redis escrow."""

        enriched_usage = _usage_event_for_attempt(attempt, usage_event)
        returns = {counter.spec.counter_key: counter.spec.reservation_usd for counter in attempt.plan.counters}
        try:
            await self._escrow.reconcile(
                namespace=attempt.namespace,
                operation_id=attempt.plan.operation_id,
                counters=attempt.plan.redis_counters,
                return_usd_by_counter=returns,
                ttl_seconds=3600,
            )
        except (
            BudgetRedisFenceMismatch,
            BudgetRedisOperationConflict,
            BudgetRedisUnavailable,
        ):
            # The provider response proves no spend, but capacity cannot be
            # returned safely while Redis is uncertain. Preserve the existing
            # recovery-required behavior until reconciliation restores the
            # escrow fence.
            return await self.record_uncertain_outcome(
                attempt,
                usage_event=usage_event,
            )

        async with self._session_factory() as session:
            usage_inserted = await insert_llm_usage_event_in_session(session, enriched_usage)
            await mark_budget_operation_provider_rejected_no_spend_in_session(
                session,
                plan=attempt.plan,
                redis_capacity_returned=True,
            )
            await session.commit()
        return usage_inserted

    async def abort_before_provider(self, attempt: AdmittedBudgetAttempt) -> None:
        """Return all escrow only when provider invocation is proven absent."""

        returns = {counter.spec.counter_key: counter.spec.reservation_usd for counter in attempt.plan.counters}
        try:
            await self._escrow.reconcile(
                namespace=attempt.namespace,
                operation_id=attempt.plan.operation_id,
                counters=attempt.plan.redis_counters,
                return_usd_by_counter=returns,
                ttl_seconds=3600,
            )
        except (
            BudgetRedisFenceMismatch,
            BudgetRedisOperationConflict,
            BudgetRedisUnavailable,
        ) as exc:
            async with self._session_factory() as session:
                await mark_budget_operation_recovery_required_in_session(
                    session,
                    plan=attempt.plan,
                )
                await session.commit()
            raise BudgetAdmissionUnavailable("Budget abort requires recovery") from exc
        if attempt.provider_started:
            async with self._session_factory() as session:
                await mark_budget_operation_proven_no_spend_in_session(
                    session,
                    plan=attempt.plan,
                    redis_capacity_returned=True,
                )
                await session.commit()


__all__ = [
    "AdmittedBudgetAttempt",
    "BudgetProviderBoundaryBatcher",
    "BudgetOperationPlanningBatcher",
    "BudgetRedisReconciliationBatcher",
    "BudgetSettlementOutcome",
    "BudgetSettlementBatcher",
    "BudgetSettlementWriteOutcome",
    "ProviderAttemptBudgetManager",
    "admitted_budget_attempt_from_snapshot",
    "admitted_budget_attempt_snapshot",
    "load_admitted_budget_attempts_in_session",
    "maximum_provider_attempt_cost_usd",
    "maximum_unit_priced_attempt_cost_usd",
    "persist_admitted_budget_attempt_snapshot_in_session",
    "settle_budget_operations_with_usage_in_session",
]
