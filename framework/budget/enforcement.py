"""Append-oriented PostgreSQL journal for Redis-admitted provider attempts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import json
from typing import Any
import uuid

import sqlalchemy as sa

from framework.budget.context import BudgetContext
from framework.budget.escrow import RedisCounterReservation, prepare_redis_counter_set
from framework.budget.grants import exact_actual_usd
from framework.budget.identity import (
    BudgetCounterSpec,
    BudgetPeriod,
    TenantShardIdentity,
    canonical_budget_subject_key,
    canonical_budget_subject_key_for,
    canonical_reporting_lineage_key,
    require_sha256_digest,
    validate_counter_set,
)


class BudgetAdmissionDenied(RuntimeError):
    """One applicable durable counter is already over its hard limit."""


class BudgetAdmissionUnavailable(RuntimeError):
    """The durable admission fence cannot be proven current."""


class BudgetCounterAuthorityMissing(BudgetAdmissionUnavailable):
    """One or more effective counters require bounded provisioning."""


class BudgetCounterFenceChanged(BudgetAdmissionUnavailable):
    """Policy, counter, or Redis authority changed before provider dispatch."""


class BudgetOperationConflict(RuntimeError):
    """An operation key was reused with incompatible durable state."""


class BudgetOperationInvariantError(RuntimeError):
    """An operation transition cannot be completed atomically."""


@dataclass(frozen=True, slots=True)
class BudgetCounterFence:
    spec: BudgetCounterSpec
    counter_generation: int
    policy_fingerprint: str
    grant_sequence_watermark: int

    def __post_init__(self) -> None:
        if self.counter_generation <= 0:
            raise ValueError("counter_generation must be positive")
        if self.grant_sequence_watermark < 0:
            raise ValueError("grant_sequence_watermark must be non-negative")
        require_sha256_digest(self.policy_fingerprint, field_name="policy_fingerprint")

    def redis_reservation(self) -> RedisCounterReservation:
        return RedisCounterReservation(
            counter_key=self.spec.counter_key,
            generation=self.counter_generation,
            policy_fingerprint=self.policy_fingerprint,
            amount_usd=self.spec.reservation_usd,
        )


@dataclass(frozen=True, slots=True)
class BudgetOperationPlan:
    operation_id: uuid.UUID
    event_key: str
    period: BudgetPeriod
    tenant_shard_key: str
    subject_key: str
    attribution_subject_key: str
    redis_epoch: int
    reservation_token: uuid.UUID
    reservation_digest: str
    counters: tuple[BudgetCounterFence, ...]
    policy_id: str = "legacy"
    policy_version: int = 1
    policy_digest: str = "0" * 64
    pricing_version: str = "legacy"
    expires_at: datetime | None = None
    # Registered by whichever transaction commits the operation: planning runs
    # in an uncommitted authority session, so it cannot persist them itself.
    subject_rows: tuple[tuple[str, str, str, str], ...] = ()
    # The reporting lineage this operation belongs to, registered by the same
    # committing transaction. Grants alone cannot cover it: attribution can
    # move to a descendant without any new capacity being granted.
    lineage_key: str = ""
    lineage_members: tuple[tuple[int, str, str, str], ...] = ()

    @property
    def redis_counters(self) -> tuple[RedisCounterReservation, ...]:
        return tuple(counter.redis_reservation() for counter in self.counters)


@dataclass(frozen=True, slots=True)
class BudgetOperationAuthorityRequest:
    event_key: str
    period: BudgetPeriod
    shard: TenantShardIdentity
    budget_context: BudgetContext
    counter_specs: tuple[BudgetCounterSpec, ...]
    policy_fingerprint_by_counter: dict[str, str]
    policy_id: str
    policy_version: int
    policy_digest: str
    pricing_version: str
    expires_at: datetime
    operation_id: uuid.UUID | None = None


_BUDGET_OPERATION_ID_NAMESPACE = uuid.UUID("9f0df30c-1b62-4b3f-8422-ecbe2fa44711")
_BUDGET_RESERVATION_TOKEN_NAMESPACE = uuid.UUID("413556f9-624c-4caf-ae29-e5f5f031d422")


def _operation_identity(request: BudgetOperationAuthorityRequest) -> tuple[uuid.UUID, uuid.UUID]:
    """Return stable identities so delivery retries cannot reserve twice."""

    material = "\x1f".join(
        (
            request.shard.tenant_shard_key,
            request.period.period_start.isoformat(),
            request.event_key,
        )
    )
    operation_id = request.operation_id or uuid.uuid5(_BUDGET_OPERATION_ID_NAMESPACE, material)
    reservation_token = uuid.uuid5(_BUDGET_RESERVATION_TOKEN_NAMESPACE, material)
    return operation_id, reservation_token


def bind_budget_operation_authority(
    authority: BudgetOperationPlan,
    request: BudgetOperationAuthorityRequest,
) -> BudgetOperationPlan:
    """Bind cached immutable counter authority to one delivery identity."""

    specs = validate_counter_set(request.counter_specs)
    if (
        authority.period != request.period
        or authority.tenant_shard_key != request.shard.tenant_shard_key
        or tuple(counter.spec for counter in authority.counters) != specs
        or authority.policy_id != request.policy_id
        or authority.policy_version != request.policy_version
        or authority.policy_digest != request.policy_digest
    ):
        raise BudgetOperationInvariantError("Cached budget authority does not match the provider attempt")
    operation_id, reservation_token = _operation_identity(request)
    return BudgetOperationPlan(
        operation_id=operation_id,
        event_key=request.event_key,
        period=request.period,
        tenant_shard_key=request.shard.tenant_shard_key,
        subject_rows=_subject_rows_for(request.budget_context),
        lineage_key=_lineage_for(request.budget_context)[0],
        lineage_members=_lineage_for(request.budget_context)[1],
        subject_key=authority.subject_key,
        attribution_subject_key=canonical_budget_subject_key_for(
            request.budget_context.effective_attribution_subject,
            context_provider=request.budget_context.provider,
        ),
        redis_epoch=authority.redis_epoch,
        reservation_token=reservation_token,
        reservation_digest=authority.reservation_digest,
        counters=authority.counters,
        policy_id=request.policy_id,
        policy_version=request.policy_version,
        policy_digest=request.policy_digest,
        pricing_version=request.pricing_version,
        expires_at=request.expires_at,
    )


def _validate_policy_identity(*, policy_id: str, policy_version: int, policy_digest: str) -> None:
    if not policy_id or policy_id != policy_id.strip() or policy_version <= 0:
        raise ValueError("Budget policy identity must be normalized and positive")
    require_sha256_digest(policy_digest, field_name="policy_digest")


async def plan_budget_operation_in_session(
    session: Any,
    *,
    event_key: str,
    period: BudgetPeriod,
    shard: TenantShardIdentity,
    budget_context: BudgetContext,
    counter_fences: tuple[BudgetCounterFence, ...],
    policy_id: str,
    policy_version: int,
    policy_digest: str,
    pricing_version: str,
    redis_epoch: int,
    expires_at: datetime,
    operation_id: uuid.UUID | None = None,
) -> BudgetOperationPlan:
    """Append a durable planned operation before any Redis reservation."""

    if not event_key or event_key != event_key.strip():
        raise ValueError("event_key must be a normalized non-empty string")
    _validate_policy_identity(
        policy_id=policy_id,
        policy_version=policy_version,
        policy_digest=policy_digest,
    )
    if not pricing_version or pricing_version != pricing_version.strip():
        raise ValueError("pricing_version must be a normalized non-empty string")
    if redis_epoch <= 0:
        raise ValueError("redis_epoch must be positive")
    if expires_at.tzinfo is None or expires_at.utcoffset() is None:
        raise ValueError("expires_at must be timezone-aware")
    specs = validate_counter_set(tuple(fence.spec for fence in counter_fences))
    fences_by_key = {fence.spec.counter_key: fence for fence in counter_fences}
    if set(fences_by_key) != {spec.counter_key for spec in specs}:
        raise ValueError("Every budget counter must have exactly one durable fence")
    ordered_fences = tuple(fences_by_key[spec.counter_key] for spec in specs)
    subject_key = canonical_budget_subject_key(budget_context)
    if subject_key != specs[0].subject_key:
        raise ValueError("Budget operation counters do not match the trusted primary subject")
    attribution_subject_key = canonical_budget_subject_key_for(
        budget_context.effective_attribution_subject,
        context_provider=budget_context.provider,
    )
    redis_counters = tuple(fence.redis_reservation() for fence in ordered_fences)
    _ordered_redis, reservation_digest = prepare_redis_counter_set(redis_counters)
    resolved_operation_id = operation_id or uuid.uuid4()
    reservation_token = uuid.uuid4()
    allocations = [
        {
            "counter_key": fence.spec.counter_key,
            "counter_generation": fence.counter_generation,
            "policy_fingerprint": fence.policy_fingerprint,
            "grant_sequence_watermark": fence.grant_sequence_watermark,
            "reservation_digest": reservation_digest,
            "reserved_cost_usd": format(fence.spec.reservation_usd, "f"),
        }
        for fence in ordered_fences
    ]
    await _ensure_context_reference_data(session, budget_context)
    result = (
        (
            await session.execute(
                sa.text(
                    """
                WITH allocation_rows AS MATERIALIZED (
                    SELECT * FROM jsonb_to_recordset(CAST(:allocations AS jsonb)) AS allocation(
                        counter_key text, counter_generation bigint, policy_fingerprint text,
                        grant_sequence_watermark bigint, reservation_digest text,
                        reserved_cost_usd numeric
                    )
                ), authority AS MATERIALIZED (
                    SELECT schema.state = 'active' AS schema_active,
                           redis.state = 'active' AND redis.redis_epoch = :redis_epoch AS redis_active
                    FROM budget_schema_state schema CROSS JOIN budget_redis_state redis
                    WHERE schema.singleton_id = 1 AND redis.singleton_id = 1
                ), matched_balances AS MATERIALIZED (
                    SELECT count(*)::bigint AS matched,
                           count(*) FILTER (WHERE balance.over_limit)::bigint AS over_limit
                    FROM allocation_rows allocation
                    JOIN budget_monthly_balances balance
                      ON balance.period_start = :period_start
                     AND balance.counter_key = allocation.counter_key
                     AND balance.counter_generation = allocation.counter_generation
                     AND balance.policy_fingerprint = allocation.policy_fingerprint
                ), inserted_operation AS (
                    INSERT INTO budget_operations (
                        period_start, operation_id, event_key, tenant_shard_key,
                        subject_key, attribution_subject_key, state, policy_id,
                        policy_version, policy_digest, pricing_version, redis_epoch,
                        reservation_token, reserved_cost_usd, expires_at
                    )
                    SELECT :period_start, :operation_id, :event_key, :tenant_shard_key,
                           :subject_key, :attribution_subject_key, 'planned', :policy_id,
                           :policy_version, :policy_digest, :pricing_version, :redis_epoch,
                           :reservation_token, :reserved_cost_usd, :expires_at
                    FROM authority, matched_balances
                    WHERE authority.schema_active AND authority.redis_active
                      AND matched_balances.matched = :counter_count
                      AND matched_balances.over_limit = 0
                    ON CONFLICT (period_start, event_key) DO NOTHING
                    RETURNING operation_id
                ), inserted_counters AS (
                    INSERT INTO budget_operation_counters (
                        period_start, operation_id, counter_key, counter_generation,
                        redis_epoch, grant_sequence_watermark, reservation_digest,
                        reserved_cost_usd
                    )
                    SELECT :period_start, operation.operation_id, allocation.counter_key,
                           allocation.counter_generation, :redis_epoch,
                           allocation.grant_sequence_watermark, allocation.reservation_digest,
                           allocation.reserved_cost_usd
                    FROM inserted_operation operation CROSS JOIN allocation_rows allocation
                    RETURNING counter_key
                )
                SELECT authority.schema_active, authority.redis_active,
                       matched_balances.matched, matched_balances.over_limit,
                       (SELECT count(*) FROM inserted_operation) AS inserted_operations,
                       (SELECT count(*) FROM inserted_counters) AS inserted_counters
                FROM authority, matched_balances
                """
                ),
                {
                    "allocations": json.dumps(allocations, separators=(",", ":")),
                    "period_start": period.period_start,
                    "operation_id": resolved_operation_id,
                    "event_key": event_key,
                    "tenant_shard_key": shard.tenant_shard_key,
                    "subject_key": subject_key,
                    "attribution_subject_key": attribution_subject_key,
                    "policy_id": policy_id,
                    "policy_version": policy_version,
                    "policy_digest": policy_digest,
                    "pricing_version": pricing_version,
                    "redis_epoch": redis_epoch,
                    "reservation_token": reservation_token,
                    "reserved_cost_usd": max(fence.spec.reservation_usd for fence in ordered_fences),
                    "expires_at": expires_at,
                    "counter_count": len(ordered_fences),
                },
            )
        )
        .mappings()
        .one_or_none()
    )
    if result is None or not result["schema_active"] or not result["redis_active"]:
        raise BudgetAdmissionUnavailable("Canonical budget admission is not active")
    if int(result["over_limit"]) > 0:
        raise BudgetAdmissionDenied("An applicable budget counter is over its hard limit")
    if int(result["matched"]) != len(ordered_fences):
        raise BudgetAdmissionUnavailable("Budget counter fences are stale or not provisioned")
    if int(result["inserted_operations"]) != 1:
        raise BudgetOperationConflict("Budget operation event key already exists")
    if int(result["inserted_counters"]) != len(ordered_fences):
        raise BudgetOperationInvariantError("Budget planned allocations are incomplete")
    return BudgetOperationPlan(
        operation_id=resolved_operation_id,
        event_key=event_key,
        period=period,
        tenant_shard_key=shard.tenant_shard_key,
        subject_rows=_subject_rows_for(budget_context),
        lineage_key=_lineage_for(budget_context)[0],
        lineage_members=_lineage_for(budget_context)[1],
        subject_key=subject_key,
        attribution_subject_key=attribution_subject_key,
        redis_epoch=redis_epoch,
        reservation_token=reservation_token,
        reservation_digest=reservation_digest,
        counters=ordered_fences,
        policy_id=policy_id,
        policy_version=policy_version,
        policy_digest=policy_digest,
        pricing_version=pricing_version,
        expires_at=expires_at,
    )


def _lineage_for(budget_context: BudgetContext) -> tuple[str, tuple[tuple[int, str, str, str], ...]]:
    """Describe the reporting lineage an operation for this context belongs to."""

    members = tuple(
        (ordinal, entry.provider, entry.subject_type, entry.subject_id)
        for ordinal, entry in enumerate(budget_context.reporting_lineage)
    )
    return canonical_reporting_lineage_key(budget_context), members


def _subject_rows_for(budget_context: BudgetContext) -> tuple[tuple[str, str, str, str], ...]:
    """Describe the subjects an operation for this context will reference."""

    primary = budget_context.primary_subject
    attribution = budget_context.effective_attribution_subject
    return (
        (
            canonical_budget_subject_key(budget_context),
            primary.provider,
            primary.subject_type,
            primary.subject_id,
        ),
        (
            canonical_budget_subject_key_for(attribution, context_provider=budget_context.provider),
            attribution.provider,
            attribution.subject_type,
            attribution.subject_id,
        ),
    )


# Reference data is immutable once written and is never removed by retention,
# so a worker only has to register a given key once. Without this the
# registration statements run on every admission and roughly double the
# pre-provider p99, which is the budgeted latency for the whole hot path.
_REGISTERED_SUBJECT_KEYS: set[str] = set()
_REGISTERED_LINEAGE_KEYS: set[str] = set()


def reset_reference_data_cache() -> None:
    """Forget what this process has registered. For tests."""

    _REGISTERED_SUBJECT_KEYS.clear()
    _REGISTERED_LINEAGE_KEYS.clear()


async def warm_reference_data_in_session(session: Any, budget_context: BudgetContext) -> None:
    """Register a session's budget reference data ahead of its first admission.

    Called once when a runtime session is issued, in a transaction that already
    commits. Every request in that session shares these rows, so paying for them
    here keeps them off the latency-budgeted admission path. Admission still
    registers them itself, so this is an optimisation rather than a dependency:
    if it never runs, the first admission simply pays as before.
    """

    await _ensure_context_reference_data(session, budget_context)


async def _ensure_context_reference_data(session: Any, *contexts: BudgetContext) -> None:
    """Reference-data registration for callers that hold contexts, not plans.

    Same invariant as _ensure_operation_reference_data; see that docstring.
    """

    if not contexts:
        return
    await _ensure_subject_rows(session, *(row for context in contexts for row in _subject_rows_for(context)))
    await _ensure_lineage_rows(session, *(_lineage_for(context) for context in contexts))


async def _ensure_operation_reference_data(session: Any, plans: tuple[BudgetOperationPlan, ...]) -> None:
    """Register every row an operation write references, in the committing transaction.

    Two kinds of state stand behind an operation, and only one of them belongs
    to capacity granting:

    * Counter authority - monthly balances, dimension sets, capacity grants -
      is granted state. A request that finds none must fail closed, and does.
    * Reference data - subjects and reporting lineage - merely describes who
      the operation is for. It is not granted, and attribution can move to a
      descendant with no new grant at all: an account drawing on its HQ pool
      keeps the same enforcement subject while reporting moves to the account.

    Registering reference data at grant time therefore loses it exactly when
    attribution changes without a grant, which is the normal case for pooled
    accounts. It has to happen here instead: planning runs in an uncommitted
    authority session, so this is the first transaction that persists anything.

    Anything an operation references but does not grant belongs in this
    function. Adding it to the grant path instead will appear to work until a
    pooled account is used.
    """

    if not plans:
        return
    await _ensure_subject_rows(session, *(row for plan in plans for row in plan.subject_rows))
    await _ensure_lineage_rows(session, *((plan.lineage_key, plan.lineage_members) for plan in plans))


async def _ensure_lineage_rows(session: Any, *lineages: tuple[str, tuple[tuple[int, str, str, str], ...]]) -> None:
    """Register reporting lineages and their members.

    Capacity grants register these too, but attribution can move to a
    descendant without any new grant, which would leave that descendant's
    lineage unregistered and silently absent from every rollup.
    """

    members: list[dict[str, Any]] = []
    documents: dict[str, list[dict[str, str]]] = {}
    for lineage_key, entries in lineages:
        if not lineage_key or not entries:
            continue
        documents[lineage_key] = [
            {"provider": provider, "subjectType": subject_type, "subjectId": subject_id}
            for _ordinal, provider, subject_type, subject_id in entries
        ]
        members.extend(
            {
                "lineage_key": lineage_key,
                "ordinal": ordinal,
                "provider": provider,
                "subject_type": subject_type,
                "subject_id": subject_id,
            }
            for ordinal, provider, subject_type, subject_id in entries
        )
    for known in list(documents):
        if known in _REGISTERED_LINEAGE_KEYS:
            del documents[known]
    members = [item for item in members if item["lineage_key"] not in _REGISTERED_LINEAGE_KEYS]
    if not members:
        return
    # Same ordering rule as the subject insert above.
    members.sort(key=lambda item: (item["lineage_key"], item["ordinal"]))
    await session.execute(
        sa.text(
            """
            WITH rows AS (
                SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS item(
                    lineage_key text, lineage_document jsonb
                )
            )
            INSERT INTO budget_reporting_lineages (lineage_key, schema_version, lineage_document)
            SELECT lineage_key, 1, lineage_document FROM rows
            ON CONFLICT (lineage_key) DO NOTHING
            """
        ),
        {
            "rows": json.dumps(
                [{"lineage_key": key, "lineage_document": documents[key]} for key in sorted(documents)],
                separators=(",", ":"),
            )
        },
    )
    await session.execute(
        sa.text(
            """
            WITH rows AS (
                SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS item(
                    lineage_key text, ordinal smallint, provider text,
                    subject_type text, subject_id text
                )
            )
            INSERT INTO budget_reporting_lineage_members (
                lineage_key, ordinal, provider, subject_type, subject_id
            )
            SELECT lineage_key, ordinal, provider, subject_type, subject_id FROM rows
            ON CONFLICT (lineage_key, ordinal) DO NOTHING
            """
        ),
        {"rows": json.dumps(members, separators=(",", ":"))},
    )
    _REGISTERED_LINEAGE_KEYS.update(item["lineage_key"] for item in members)


async def _ensure_subject_rows(session: Any, *subject_rows: tuple[str, str, str, str]) -> None:
    """Register the subjects an operation references before it is written.

    Capacity grants already register subjects, but attribution can change
    without a new grant: an account that draws on its HQ pool keeps the same
    enforcement subject while reporting moves to the account. The operation
    row references both, so both must exist first. Idempotent and confined to
    the caller's transaction.
    """

    rows: dict[str, dict[str, str]] = {
        subject_key: {
            "subject_key": subject_key,
            "provider": provider,
            "subject_type": subject_type,
            "subject_id": subject_id,
        }
        for subject_key, provider, subject_type, subject_id in subject_rows
    }
    if not rows:
        return
    # Concurrent admissions in one tenant insert overlapping subjects. Ordering
    # every statement by key means they take the speculative-insert locks in the
    # same sequence and queue instead of deadlocking.
    ordered_rows = [rows[key] for key in sorted(rows) if key not in _REGISTERED_SUBJECT_KEYS]
    if not ordered_rows:
        return
    await session.execute(
        sa.text(
            """
            WITH rows AS (
                SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS item(
                    subject_key text, provider text, subject_type text, subject_id text
                )
            )
            INSERT INTO budget_subjects (subject_key, provider, subject_type, subject_id)
            SELECT subject_key, provider, subject_type, subject_id FROM rows
            ON CONFLICT (subject_key) DO NOTHING
            """
        ),
        {"rows": json.dumps(ordered_rows, separators=(",", ":"))},
    )
    # Only after the statement succeeds, so a failed transaction re-registers.
    _REGISTERED_SUBJECT_KEYS.update(row["subject_key"] for row in ordered_rows)


async def plan_budget_operation_from_authority_in_session(
    session: Any,
    *,
    event_key: str,
    period: BudgetPeriod,
    shard: TenantShardIdentity,
    budget_context: BudgetContext,
    counter_specs: tuple[BudgetCounterSpec, ...],
    policy_fingerprint_by_counter: dict[str, str],
    policy_id: str,
    policy_version: int,
    policy_digest: str,
    pricing_version: str,
    expires_at: datetime,
    operation_id: uuid.UUID | None = None,
) -> BudgetOperationPlan:
    """Read fences and epoch while appending one steady-state operation.

    The tenant database is the shard. This statement performs no shared
    monthly-balance mutation or lock; it only proves the current authority and
    appends operation-local journal rows.
    """

    if not event_key or event_key != event_key.strip():
        raise ValueError("event_key must be a normalized non-empty string")
    _validate_policy_identity(
        policy_id=policy_id,
        policy_version=policy_version,
        policy_digest=policy_digest,
    )
    if not pricing_version or pricing_version != pricing_version.strip():
        raise ValueError("pricing_version must be a normalized non-empty string")
    if expires_at.tzinfo is None or expires_at.utcoffset() is None:
        raise ValueError("expires_at must be timezone-aware")
    specs = validate_counter_set(counter_specs)
    expected_keys = {spec.counter_key for spec in specs}
    if set(policy_fingerprint_by_counter) != expected_keys:
        raise ValueError("Every budget counter must have one expected policy fingerprint")
    for fingerprint in policy_fingerprint_by_counter.values():
        require_sha256_digest(fingerprint, field_name="policy_fingerprint")
    subject_key = canonical_budget_subject_key(budget_context)
    if subject_key != specs[0].subject_key:
        raise ValueError("Budget operation counters do not match the trusted primary subject")
    attribution_subject_key = canonical_budget_subject_key_for(
        budget_context.effective_attribution_subject,
        context_provider=budget_context.provider,
    )
    resolved_operation_id = operation_id or uuid.uuid4()
    reservation_token = uuid.uuid4()
    await _ensure_context_reference_data(session, budget_context)
    rows = [
        {
            "counter_key": spec.counter_key,
            "subject_key": spec.subject_key,
            "counter_kind": spec.counter_kind,
            "dimension_set_key": spec.dimension_set_key,
            "monthly_cap_usd": format(spec.monthly_cap_usd, "f"),
            "reservation_usd": format(spec.reservation_usd, "f"),
            "policy_fingerprint": policy_fingerprint_by_counter[spec.counter_key],
        }
        for spec in specs
    ]
    result = (
        (
            await session.execute(
                sa.text(
                    """
                WITH requested AS MATERIALIZED (
                    SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS item(
                        counter_key text, subject_key text, counter_kind text,
                        dimension_set_key text, monthly_cap_usd numeric,
                        reservation_usd numeric, policy_fingerprint text
                    )
                ), authority AS MATERIALIZED (
                    SELECT schema.state AS schema_state, redis.state AS redis_state,
                           redis.redis_epoch
                    FROM budget_schema_state schema CROSS JOIN budget_redis_state redis
                    WHERE schema.singleton_id = 1 AND redis.singleton_id = 1
                ), matched AS MATERIALIZED (
                    SELECT requested.*, balance.counter_generation, balance.over_limit
                    FROM requested
                    JOIN budget_policy_active active
                      ON active.policy_id = :policy_id
                     AND active.active_version = :policy_version
                    JOIN budget_monthly_balances balance
                      ON balance.period_start = :period_start
                     AND balance.counter_key = requested.counter_key
                     AND balance.subject_key = requested.subject_key
                     AND balance.counter_kind = requested.counter_kind
                     AND balance.dimension_set_key = requested.dimension_set_key
                     AND balance.monthly_cap_usd = requested.monthly_cap_usd
                     AND balance.policy_fingerprint = requested.policy_fingerprint
                ), stats AS MATERIALIZED (
                    SELECT count(*)::bigint AS matched_count,
                           count(*) FILTER (WHERE over_limit)::bigint AS over_limit_count
                    FROM matched
                ), reservation_identity AS MATERIALIZED (
                    SELECT encode(
                        digest(
                            convert_to(
                                '[' || string_agg(
                                    format(
                                        '["%s",%s,"%s",%s]',
                                        counter_key,
                                        counter_generation,
                                        policy_fingerprint,
                                        (reservation_usd * 100000000)::bigint
                                    ),
                                    ',' ORDER BY counter_key
                                ) || ']',
                                'UTF8'
                            ),
                            'sha256'
                        ),
                        'hex'
                    ) AS reservation_digest
                    FROM matched
                ), inserted_operation AS (
                    INSERT INTO budget_operations (
                        period_start, operation_id, event_key, tenant_shard_key,
                        subject_key, attribution_subject_key, state, policy_id,
                        policy_version, policy_digest, pricing_version, redis_epoch,
                        reservation_token, reserved_cost_usd, expires_at
                    )
                    SELECT :period_start, :operation_id, :event_key, :tenant_shard_key,
                           :subject_key, :attribution_subject_key, 'planned', :policy_id,
                           :policy_version, :policy_digest, :pricing_version,
                           authority.redis_epoch, :reservation_token,
                           :reserved_cost_usd, :expires_at
                    FROM authority, stats, reservation_identity
                    WHERE authority.schema_state = 'active'
                      AND authority.redis_state = 'active'
                      AND stats.matched_count = :counter_count
                      AND stats.over_limit_count = 0
                    ON CONFLICT (period_start, event_key) DO NOTHING
                    RETURNING operation_id
                ), inserted_counters AS (
                    INSERT INTO budget_operation_counters (
                        period_start, operation_id, counter_key, counter_generation,
                        redis_epoch, grant_sequence_watermark, reservation_digest,
                        reserved_cost_usd
                    )
                    SELECT :period_start, operation.operation_id, matched.counter_key,
                           matched.counter_generation, authority.redis_epoch, 0,
                           reservation_identity.reservation_digest, matched.reservation_usd
                    FROM inserted_operation operation, matched, authority, reservation_identity
                    RETURNING counter_key
                )
                SELECT authority.schema_state, authority.redis_state,
                       authority.redis_epoch, stats.matched_count,
                       stats.over_limit_count,
                       (SELECT count(*) FROM inserted_operation) AS inserted_operations,
                       (SELECT count(*) FROM inserted_counters) AS inserted_counters,
                       reservation_identity.reservation_digest,
                       COALESCE(
                           (SELECT jsonb_agg(
                               jsonb_build_object(
                                   'counter_key', counter_key,
                                   'counter_generation', counter_generation
                               ) ORDER BY counter_key
                           ) FROM matched),
                           '[]'::jsonb
                       ) AS matched_fences
                FROM authority, stats, reservation_identity
                """
                ),
                {
                    "rows": json.dumps(rows, separators=(",", ":")),
                    "period_start": period.period_start,
                    "operation_id": resolved_operation_id,
                    "event_key": event_key,
                    "tenant_shard_key": shard.tenant_shard_key,
                    "subject_key": subject_key,
                    "attribution_subject_key": attribution_subject_key,
                    "policy_id": policy_id,
                    "policy_version": policy_version,
                    "policy_digest": policy_digest,
                    "pricing_version": pricing_version,
                    "reservation_token": reservation_token,
                    "reserved_cost_usd": max(spec.reservation_usd for spec in specs),
                    "expires_at": expires_at,
                    "counter_count": len(specs),
                },
            )
        )
        .mappings()
        .one_or_none()
    )
    if result is None or result["schema_state"] != "active" or result["redis_state"] != "active":
        raise BudgetAdmissionUnavailable("Canonical budget admission is not active")
    if int(result["over_limit_count"]) > 0:
        raise BudgetAdmissionDenied("An applicable budget counter is over its hard limit")
    if int(result["matched_count"]) != len(specs):
        raise BudgetCounterAuthorityMissing("Budget counter fences are stale or not provisioned")
    if int(result["inserted_operations"]) != 1:
        raise BudgetOperationConflict("Budget operation event key already exists")
    if int(result["inserted_counters"]) != len(specs):
        raise BudgetOperationInvariantError("Budget planned allocations are incomplete")
    generation_by_key = {str(item["counter_key"]): int(item["counter_generation"]) for item in result["matched_fences"]}
    fences = tuple(
        BudgetCounterFence(
            spec=spec,
            counter_generation=generation_by_key[spec.counter_key],
            policy_fingerprint=policy_fingerprint_by_counter[spec.counter_key],
            grant_sequence_watermark=0,
        )
        for spec in specs
    )
    redis_counters = tuple(fence.redis_reservation() for fence in fences)
    _ordered_redis, reservation_digest = prepare_redis_counter_set(redis_counters)
    if str(result["reservation_digest"]) != reservation_digest:
        raise BudgetOperationInvariantError("Budget reservation identity does not match its journal")
    return BudgetOperationPlan(
        operation_id=resolved_operation_id,
        event_key=event_key,
        period=period,
        tenant_shard_key=shard.tenant_shard_key,
        subject_rows=_subject_rows_for(budget_context),
        lineage_key=_lineage_for(budget_context)[0],
        lineage_members=_lineage_for(budget_context)[1],
        subject_key=subject_key,
        attribution_subject_key=attribution_subject_key,
        redis_epoch=int(result["redis_epoch"]),
        reservation_token=reservation_token,
        reservation_digest=reservation_digest,
        counters=fences,
        policy_id=policy_id,
        policy_version=policy_version,
        policy_digest=policy_digest,
        pricing_version=pricing_version,
        expires_at=expires_at,
    )


async def plan_budget_operations_from_authority_in_session(
    session: Any,
    *,
    requests: tuple[BudgetOperationAuthorityRequest, ...],
    write_journal: bool = True,
) -> tuple[BudgetOperationPlan, ...]:
    """Resolve current fences and optionally append planned operation journals."""

    if not requests or len(requests) > 500:
        raise ValueError("Budget operation plan batch size must be between 1 and 500")
    operations: list[dict[str, Any]] = []
    counters: list[dict[str, Any]] = []
    prepared: list[dict[str, Any]] = []
    seen_event_keys: set[tuple[str, str]] = set()
    for ordinal, request in enumerate(requests):
        event_key = request.event_key
        period = request.period
        shard = request.shard
        budget_context = request.budget_context
        policy_id = request.policy_id
        policy_version = request.policy_version
        policy_digest = request.policy_digest
        pricing_version = request.pricing_version
        expires_at = request.expires_at
        if not event_key or event_key != event_key.strip():
            raise ValueError("event_key must be a normalized non-empty string")
        _validate_policy_identity(
            policy_id=policy_id,
            policy_version=policy_version,
            policy_digest=policy_digest,
        )
        if not pricing_version or pricing_version != pricing_version.strip():
            raise ValueError("pricing_version must be a normalized non-empty string")
        if expires_at.tzinfo is None or expires_at.utcoffset() is None:
            raise ValueError("expires_at must be timezone-aware")
        specs = validate_counter_set(request.counter_specs)
        fingerprints = request.policy_fingerprint_by_counter
        if set(fingerprints) != {spec.counter_key for spec in specs}:
            raise ValueError("Every budget counter must have one expected policy fingerprint")
        for fingerprint in fingerprints.values():
            require_sha256_digest(fingerprint, field_name="policy_fingerprint")
        subject_key = canonical_budget_subject_key(budget_context)
        if subject_key != specs[0].subject_key:
            raise ValueError("Budget operation counters do not match the trusted primary subject")
        attribution_subject_key = canonical_budget_subject_key_for(
            budget_context.effective_attribution_subject,
            context_provider=budget_context.provider,
        )
        identity = (period.period_start.isoformat(), event_key)
        if identity in seen_event_keys:
            raise ValueError("Budget operation plan batch contains duplicate event keys")
        seen_event_keys.add(identity)
        operation_id, reservation_token = _operation_identity(request)
        operations.append(
            {
                "ordinal": ordinal,
                "period_start": period.period_start.isoformat(),
                "operation_id": str(operation_id),
                "event_key": event_key,
                "tenant_shard_key": shard.tenant_shard_key,
                "subject_key": subject_key,
                "attribution_subject_key": attribution_subject_key,
                "policy_id": policy_id,
                "policy_version": policy_version,
                "policy_digest": policy_digest,
                "pricing_version": pricing_version,
                "reservation_token": str(reservation_token),
                "reserved_cost_usd": format(max(spec.reservation_usd for spec in specs), "f"),
                "expires_at": expires_at.isoformat(),
                "counter_count": len(specs),
            }
        )
        counters.extend(
            {
                "ordinal": ordinal,
                "counter_key": spec.counter_key,
                "subject_key": spec.subject_key,
                "counter_kind": spec.counter_kind,
                "dimension_set_key": spec.dimension_set_key,
                "monthly_cap_usd": format(spec.monthly_cap_usd, "f"),
                "reservation_usd": format(spec.reservation_usd, "f"),
                "policy_fingerprint": fingerprints[spec.counter_key],
            }
            for spec in specs
        )
        prepared.append(
            {
                "operation_id": operation_id,
                "reservation_token": reservation_token,
                "period": period,
                "shard": shard,
                "event_key": event_key,
                "subject_key": subject_key,
                "attribution_subject_key": attribution_subject_key,
                "specs": specs,
                "fingerprints": fingerprints,
                "subject_rows": _subject_rows_for(budget_context),
                "lineage": _lineage_for(budget_context),
            }
        )

    rows = (
        (
            await session.execute(
                sa.text(
                    """
                WITH requested_operations AS MATERIALIZED (
                    SELECT * FROM jsonb_to_recordset(CAST(:operations AS jsonb)) AS operation(
                        ordinal integer, period_start date, operation_id uuid, event_key text,
                        tenant_shard_key text, subject_key text, attribution_subject_key text,
                        policy_id text, policy_version bigint, policy_digest text,
                        pricing_version text, reservation_token uuid, reserved_cost_usd numeric,
                        expires_at timestamptz, counter_count integer
                    )
                ), requested_counters AS MATERIALIZED (
                    SELECT * FROM jsonb_to_recordset(CAST(:counters AS jsonb)) AS counter(
                        ordinal integer, counter_key text, subject_key text, counter_kind text,
                        dimension_set_key text, monthly_cap_usd numeric,
                        reservation_usd numeric, policy_fingerprint text
                    )
                ), authority AS MATERIALIZED (
                    SELECT schema.state AS schema_state, redis.state AS redis_state,
                           redis.redis_epoch
                    FROM budget_schema_state schema CROSS JOIN budget_redis_state redis
                    WHERE schema.singleton_id = 1 AND redis.singleton_id = 1
                ), matched AS MATERIALIZED (
                    SELECT requested.*, balance.counter_generation, balance.over_limit
                    FROM requested_counters requested
                    JOIN requested_operations operation USING (ordinal)
                    JOIN budget_policy_active active
                      ON active.policy_id = operation.policy_id
                     AND active.active_version = operation.policy_version
                    JOIN budget_monthly_balances balance
                      ON balance.period_start = operation.period_start
                     AND balance.counter_key = requested.counter_key
                     AND balance.subject_key = requested.subject_key
                     AND balance.counter_kind = requested.counter_kind
                     AND balance.dimension_set_key = requested.dimension_set_key
                     AND balance.monthly_cap_usd = requested.monthly_cap_usd
                     AND balance.policy_fingerprint = requested.policy_fingerprint
                ), stats AS MATERIALIZED (
                    SELECT operation.ordinal,
                           count(matched.counter_key)::bigint AS matched_count,
                           count(matched.counter_key) FILTER (WHERE matched.over_limit)::bigint
                               AS over_limit_count
                    FROM requested_operations operation
                    LEFT JOIN matched USING (ordinal)
                    GROUP BY operation.ordinal
                ), reservation_identities AS MATERIALIZED (
                    SELECT operation.ordinal,
                           encode(
                               digest(
                                   convert_to(
                                       '[' || string_agg(
                                           format(
                                               '["%s",%s,"%s",%s]',
                                               matched.counter_key,
                                               matched.counter_generation,
                                               matched.policy_fingerprint,
                                               (matched.reservation_usd * 100000000)::bigint
                                           ),
                                           ',' ORDER BY matched.counter_key
                                       ) || ']',
                                       'UTF8'
                                   ),
                                   'sha256'
                               ),
                               'hex'
                           ) AS reservation_digest
                    FROM requested_operations operation
                    LEFT JOIN matched USING (ordinal)
                    GROUP BY operation.ordinal
                ), inserted_operations AS (
                    INSERT INTO budget_operations (
                        period_start, operation_id, event_key, tenant_shard_key,
                        subject_key, attribution_subject_key, state, policy_id,
                        policy_version, policy_digest, pricing_version, redis_epoch,
                        reservation_token, reserved_cost_usd, expires_at
                    )
                    SELECT operation.period_start, operation.operation_id, operation.event_key,
                           operation.tenant_shard_key, operation.subject_key,
                           operation.attribution_subject_key, 'planned', operation.policy_id,
                           operation.policy_version, operation.policy_digest,
                           operation.pricing_version, authority.redis_epoch,
                           operation.reservation_token, operation.reserved_cost_usd,
                           operation.expires_at
                    FROM requested_operations operation
                    JOIN stats USING (ordinal)
                    JOIN reservation_identities USING (ordinal)
                    CROSS JOIN authority
                    WHERE :write_journal
                      AND authority.schema_state = 'active'
                      AND authority.redis_state = 'active'
                      AND stats.matched_count = operation.counter_count
                      AND stats.over_limit_count = 0
                      AND reservation_identities.reservation_digest IS NOT NULL
                    ON CONFLICT (period_start, event_key) DO NOTHING
                    RETURNING period_start, operation_id
                ), inserted_counters AS (
                    INSERT INTO budget_operation_counters (
                        period_start, operation_id, counter_key, counter_generation,
                        redis_epoch, grant_sequence_watermark, reservation_digest,
                        reserved_cost_usd
                    )
                    SELECT operation.period_start, operation.operation_id, matched.counter_key,
                           matched.counter_generation, authority.redis_epoch, 0,
                           identity.reservation_digest, matched.reservation_usd
                    FROM requested_operations operation
                    JOIN inserted_operations inserted USING (period_start, operation_id)
                    JOIN matched USING (ordinal)
                    JOIN reservation_identities identity USING (ordinal)
                    CROSS JOIN authority
                    RETURNING period_start, operation_id, counter_key
                )
                SELECT operation.ordinal, authority.schema_state, authority.redis_state,
                       authority.redis_epoch, stats.matched_count, stats.over_limit_count,
                       identity.reservation_digest,
                       (SELECT count(*) FROM inserted_operations inserted
                        WHERE inserted.period_start = operation.period_start
                          AND inserted.operation_id = operation.operation_id) AS inserted_operations,
                       (SELECT count(*) FROM inserted_counters inserted
                        WHERE inserted.period_start = operation.period_start
                          AND inserted.operation_id = operation.operation_id) AS inserted_counters,
                       COALESCE(
                           (SELECT jsonb_agg(
                               jsonb_build_object(
                                   'counter_key', matched.counter_key,
                                   'counter_generation', matched.counter_generation
                               ) ORDER BY matched.counter_key
                           ) FROM matched WHERE matched.ordinal = operation.ordinal),
                           '[]'::jsonb
                       ) AS matched_fences
                FROM requested_operations operation
                JOIN stats USING (ordinal)
                JOIN reservation_identities identity USING (ordinal)
                CROSS JOIN authority
                ORDER BY operation.ordinal
                """
                ),
                {
                    "operations": json.dumps(operations, separators=(",", ":"), sort_keys=True),
                    "counters": json.dumps(counters, separators=(",", ":"), sort_keys=True),
                    "write_journal": write_journal,
                },
            )
        )
        .mappings()
        .all()
    )
    if len(rows) != len(prepared):
        raise BudgetOperationInvariantError("Budget operation plan batch returned an incomplete result")
    plans: list[BudgetOperationPlan] = []
    for row, item in zip(rows, prepared, strict=True):
        specs = item["specs"]
        if row["schema_state"] != "active" or row["redis_state"] != "active":
            raise BudgetAdmissionUnavailable("Canonical budget admission is not active")
        if int(row["over_limit_count"]) > 0:
            raise BudgetAdmissionDenied("An applicable budget counter is over its hard limit")
        if int(row["matched_count"]) != len(specs):
            raise BudgetCounterAuthorityMissing("Budget counter fences are stale or not provisioned")
        if write_journal:
            if int(row["inserted_operations"]) != 1:
                raise BudgetOperationConflict("Budget operation event key already exists")
            if int(row["inserted_counters"]) != len(specs):
                raise BudgetOperationInvariantError("Budget planned allocations are incomplete")
        generations = {str(fence["counter_key"]): int(fence["counter_generation"]) for fence in row["matched_fences"]}
        fences = tuple(
            BudgetCounterFence(
                spec=spec,
                counter_generation=generations[spec.counter_key],
                policy_fingerprint=item["fingerprints"][spec.counter_key],
                grant_sequence_watermark=0,
            )
            for spec in specs
        )
        _ordered, reservation_digest = prepare_redis_counter_set(tuple(fence.redis_reservation() for fence in fences))
        if str(row["reservation_digest"]) != reservation_digest:
            raise BudgetOperationInvariantError("Budget reservation identity does not match its journal")
        plans.append(
            BudgetOperationPlan(
                operation_id=item["operation_id"],
                event_key=item["event_key"],
                period=item["period"],
                tenant_shard_key=item["shard"].tenant_shard_key,
                subject_rows=item["subject_rows"],
                lineage_key=item["lineage"][0],
                lineage_members=item["lineage"][1],
                subject_key=item["subject_key"],
                attribution_subject_key=item["attribution_subject_key"],
                redis_epoch=int(row["redis_epoch"]),
                reservation_token=item["reservation_token"],
                reservation_digest=reservation_digest,
                counters=fences,
                policy_id=requests[int(row["ordinal"])].policy_id,
                policy_version=requests[int(row["ordinal"])].policy_version,
                policy_digest=requests[int(row["ordinal"])].policy_digest,
                pricing_version=requests[int(row["ordinal"])].pricing_version,
                expires_at=requests[int(row["ordinal"])].expires_at,
            )
        )
    return tuple(plans)


async def refresh_planned_operation_grant_watermarks_in_session(
    session: Any,
    *,
    plan: BudgetOperationPlan,
    grant_sequence_by_counter: dict[str, int],
) -> None:
    """Refresh only operation-local recovery evidence after one bounded refill."""

    if set(grant_sequence_by_counter) != {counter.spec.counter_key for counter in plan.counters}:
        raise ValueError("Grant watermark refresh requires every operation counter")
    if any(sequence <= 0 for sequence in grant_sequence_by_counter.values()):
        raise ValueError("Refreshed grant sequences must be positive")
    rows = [
        {"counter_key": key, "grant_sequence": sequence} for key, sequence in sorted(grant_sequence_by_counter.items())
    ]
    result = await session.execute(
        sa.text(
            """
            WITH rows AS (
                SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS item(
                    counter_key text, grant_sequence bigint
                )
            )
            UPDATE budget_operation_counters allocation
            SET grant_sequence_watermark = GREATEST(
                    allocation.grant_sequence_watermark, rows.grant_sequence
                )
            FROM rows, budget_operations operation
            WHERE allocation.period_start = :period_start
              AND allocation.operation_id = :operation_id
              AND allocation.counter_key = rows.counter_key
              AND operation.period_start = allocation.period_start
              AND operation.operation_id = allocation.operation_id
              AND operation.state = 'planned'
            RETURNING allocation.counter_key
            """
        ),
        {
            "rows": json.dumps(rows, separators=(",", ":")),
            "period_start": plan.period.period_start,
            "operation_id": plan.operation_id,
        },
    )
    if len(result.mappings().all()) != len(plan.counters):
        raise BudgetOperationInvariantError("Planned operation grant watermark refresh was incomplete")


async def mark_budget_operation_reserved_in_session(
    session: Any,
    *,
    plan: BudgetOperationPlan,
) -> bool:
    """Durably acknowledge the Redis reservation before provider invocation."""

    result = (
        (
            await session.execute(
                sa.text(
                    """
                WITH authority AS MATERIALIZED (
                    SELECT state, redis_epoch
                    FROM budget_redis_state
                    WHERE singleton_id = 1
                    FOR SHARE
                ), selected AS MATERIALIZED (
                    SELECT state FROM budget_operations
                    WHERE period_start = :period_start AND operation_id = :operation_id
                    FOR UPDATE
                ), inserted_events AS (
                    INSERT INTO budget_counter_events (
                        period_start, operation_id, counter_key, redis_epoch,
                        counter_generation, event_kind, reserved_cost_usd
                    )
                    SELECT allocation.period_start, allocation.operation_id,
                           allocation.counter_key, allocation.redis_epoch,
                           allocation.counter_generation, 'reserved',
                           allocation.reserved_cost_usd
                    FROM budget_operation_counters allocation, selected, authority
                    WHERE allocation.period_start = :period_start
                      AND allocation.operation_id = :operation_id
                      AND selected.state = 'planned'
                      AND authority.state = 'active'
                      AND authority.redis_epoch = :redis_epoch
                    ON CONFLICT (period_start, operation_id, counter_key, event_kind) DO NOTHING
                    RETURNING counter_key
                ), updated AS (
                    UPDATE budget_operations operation
                    SET state = 'reserved', updated_at = now()
                    FROM selected
                    WHERE operation.period_start = :period_start
                      AND operation.operation_id = :operation_id
                      AND selected.state = 'planned'
                      AND (SELECT count(*) FROM inserted_events) = :counter_count
                    RETURNING operation.operation_id
                )
                SELECT (SELECT state FROM selected) AS prior_state,
                       (SELECT count(*) FROM inserted_events) AS inserted_events,
                       EXISTS (SELECT 1 FROM updated) AS updated
                """
                ),
                {
                    "period_start": plan.period.period_start,
                    "operation_id": plan.operation_id,
                    "redis_epoch": plan.redis_epoch,
                    "counter_count": len(plan.counters),
                },
            )
        )
        .mappings()
        .one()
    )
    if result["prior_state"] == "reserved":
        return False
    if result["prior_state"] != "planned" or not result["updated"]:
        raise BudgetOperationInvariantError("Budget operation could not enter reserved state")
    if int(result["inserted_events"]) != len(plan.counters):
        raise BudgetOperationInvariantError("Budget reservation event journal is incomplete")
    return True


async def mark_budget_operation_recovery_required_in_session(
    session: Any,
    *,
    plan: BudgetOperationPlan,
) -> bool:
    """Park an uncertain Redis or provider outcome without returning capacity."""

    result = await session.execute(
        sa.text(
            """
            UPDATE budget_operations
            SET state = 'recovery_required', outcome_certainty = 'uncertain', updated_at = now()
            WHERE period_start = :period_start AND operation_id = :operation_id
              AND state IN ('planned', 'reserved')
            RETURNING operation_id
            """
        ),
        {"period_start": plan.period.period_start, "operation_id": plan.operation_id},
    )
    return result.scalar_one_or_none() is not None


async def mark_budget_operation_provider_started_in_session(
    session: Any,
    *,
    plan: BudgetOperationPlan,
    attempt_snapshot: dict[str, Any] | None = None,
) -> bool:
    """Record the irreversible provider-call boundary before network dispatch."""

    outcomes = await mark_budget_operations_provider_started_in_session(
        session,
        attempts=((plan, attempt_snapshot),),
    )
    return outcomes[0]


async def insert_budget_operations_provider_ready_in_session(
    session: Any,
    *,
    attempts: tuple[tuple[BudgetOperationPlan, dict[str, Any]], ...],
) -> tuple[bool, ...]:
    """Append Redis-reserved attempts and their provider boundary in one commit.

    Redis admission happens before this statement. The statement revalidates the
    durable epoch and every counter generation, then atomically inserts the
    operation, allocations, reservation events, and provider-start timestamp.
    A conflicting delivery fails closed instead of authorizing a second call.
    """

    if not attempts or len(attempts) > 500:
        raise ValueError("Provider-ready batch size must be between 1 and 500")
    if len({plan.operation_id for plan, _snapshot in attempts}) != len(attempts):
        raise ValueError("Provider-ready batch contains duplicate operations")
    # Planning runs in an uncommitted authority session, so this - the
    # transaction that actually commits the operation - registers the subjects
    # the rows reference.
    await _ensure_operation_reference_data(session, tuple(plan for plan, _snapshot in attempts))

    operations: list[dict[str, Any]] = []
    counters: list[dict[str, Any]] = []
    for ordinal, (plan, snapshot) in enumerate(attempts):
        if not isinstance(snapshot, dict) or plan.expires_at is None:
            raise ValueError("Provider-ready attempts require a snapshot and expiry")
        _validate_policy_identity(
            policy_id=plan.policy_id,
            policy_version=plan.policy_version,
            policy_digest=plan.policy_digest,
        )
        operations.append(
            {
                "ordinal": ordinal,
                "period_start": plan.period.period_start.isoformat(),
                "operation_id": str(plan.operation_id),
                "event_key": plan.event_key,
                "tenant_shard_key": plan.tenant_shard_key,
                "subject_key": plan.subject_key,
                "attribution_subject_key": plan.attribution_subject_key,
                "policy_id": plan.policy_id,
                "policy_version": plan.policy_version,
                "policy_digest": plan.policy_digest,
                "pricing_version": plan.pricing_version,
                "redis_epoch": plan.redis_epoch,
                "reservation_token": str(plan.reservation_token),
                "reservation_digest": plan.reservation_digest,
                "reserved_cost_usd": format(max(counter.spec.reservation_usd for counter in plan.counters), "f"),
                "expires_at": plan.expires_at.isoformat(),
                "counter_count": len(plan.counters),
                "attempt_snapshot": snapshot,
            }
        )
        counters.extend(
            {
                "ordinal": ordinal,
                "counter_key": counter.spec.counter_key,
                "counter_generation": counter.counter_generation,
                "policy_fingerprint": counter.policy_fingerprint,
                "grant_sequence_watermark": counter.grant_sequence_watermark,
                "reservation_digest": plan.reservation_digest,
                "reserved_cost_usd": format(counter.spec.reservation_usd, "f"),
            }
            for counter in plan.counters
        )

    rows = (
        (
            await session.execute(
                sa.text(
                    """
                WITH requested_operations AS MATERIALIZED (
                    SELECT * FROM jsonb_to_recordset(CAST(:operations AS jsonb)) AS operation(
                        ordinal integer, period_start date, operation_id uuid, event_key text,
                        tenant_shard_key text, subject_key text, attribution_subject_key text,
                        policy_id text, policy_version bigint, policy_digest text,
                        pricing_version text, redis_epoch bigint, reservation_token uuid,
                        reservation_digest text, reserved_cost_usd numeric,
                        expires_at timestamptz, counter_count integer, attempt_snapshot jsonb
                    )
                ), requested_counters AS MATERIALIZED (
                    SELECT * FROM jsonb_to_recordset(CAST(:counters AS jsonb)) AS counter(
                        ordinal integer, counter_key text, counter_generation bigint,
                        policy_fingerprint text, grant_sequence_watermark bigint,
                        reservation_digest text, reserved_cost_usd numeric
                    )
                ), authority AS MATERIALIZED (
                    SELECT schema.state AS schema_state, redis.state AS redis_state,
                           redis.redis_epoch
                    FROM budget_schema_state schema CROSS JOIN budget_redis_state redis
                    WHERE schema.singleton_id = 1 AND redis.singleton_id = 1
                ), matched AS MATERIALIZED (
                    SELECT counter.ordinal, counter.counter_key
                    FROM requested_counters counter
                    JOIN requested_operations operation USING (ordinal)
                    JOIN budget_policy_active active
                      ON active.policy_id = operation.policy_id
                     AND active.active_version = operation.policy_version
                    JOIN budget_monthly_balances balance
                      ON balance.period_start = operation.period_start
                     AND balance.counter_key = counter.counter_key
                     AND balance.counter_generation = counter.counter_generation
                     AND balance.policy_fingerprint = counter.policy_fingerprint
                     AND NOT balance.over_limit
                    CROSS JOIN authority
                    WHERE authority.schema_state = 'active'
                      AND authority.redis_state = 'active'
                      AND authority.redis_epoch = operation.redis_epoch
                ), stats AS MATERIALIZED (
                    SELECT operation.ordinal,
                           count(matched.counter_key)::bigint AS matched_count
                    FROM requested_operations operation
                    LEFT JOIN matched USING (ordinal)
                    GROUP BY operation.ordinal
                ), inserted_operations AS (
                    INSERT INTO budget_operations (
                        period_start, operation_id, event_key, tenant_shard_key,
                        subject_key, attribution_subject_key, state, policy_id,
                        policy_version, policy_digest, pricing_version, redis_epoch,
                        reservation_token, reserved_cost_usd, expires_at,
                        provider_started_at, attempt_snapshot
                    )
                    SELECT operation.period_start, operation.operation_id, operation.event_key,
                           operation.tenant_shard_key, operation.subject_key,
                           operation.attribution_subject_key, 'reserved', operation.policy_id,
                           operation.policy_version, operation.policy_digest,
                           operation.pricing_version, operation.redis_epoch,
                           operation.reservation_token, operation.reserved_cost_usd,
                           operation.expires_at, now(), operation.attempt_snapshot
                    FROM requested_operations operation
                    JOIN stats USING (ordinal)
                    WHERE stats.matched_count = operation.counter_count
                    ON CONFLICT (period_start, event_key) DO NOTHING
                    RETURNING period_start, operation_id
                ), inserted_counters AS (
                    INSERT INTO budget_operation_counters (
                        period_start, operation_id, counter_key, counter_generation,
                        redis_epoch, grant_sequence_watermark, reservation_digest,
                        reserved_cost_usd
                    )
                    SELECT operation.period_start, operation.operation_id, counter.counter_key,
                           counter.counter_generation, operation.redis_epoch,
                           counter.grant_sequence_watermark, counter.reservation_digest,
                           counter.reserved_cost_usd
                    FROM requested_operations operation
                    JOIN inserted_operations inserted USING (period_start, operation_id)
                    JOIN requested_counters counter USING (ordinal)
                    RETURNING period_start, operation_id, counter_key, counter_generation,
                              redis_epoch, reserved_cost_usd
                ), inserted_events AS (
                    INSERT INTO budget_counter_events (
                        period_start, operation_id, counter_key, redis_epoch,
                        counter_generation, event_kind, reserved_cost_usd
                    )
                    SELECT period_start, operation_id, counter_key, redis_epoch,
                           counter_generation, 'reserved', reserved_cost_usd
                    FROM inserted_counters
                    RETURNING period_start, operation_id, counter_key
                )
                SELECT operation.ordinal, stats.matched_count,
                       (SELECT count(*) FROM inserted_operations inserted
                        WHERE inserted.period_start = operation.period_start
                          AND inserted.operation_id = operation.operation_id) AS operation_count,
                       (SELECT count(*) FROM inserted_counters inserted
                        WHERE inserted.period_start = operation.period_start
                          AND inserted.operation_id = operation.operation_id) AS counter_count,
                       (SELECT count(*) FROM inserted_events event
                        WHERE event.period_start = operation.period_start
                          AND event.operation_id = operation.operation_id) AS event_count
                FROM requested_operations operation
                JOIN stats USING (ordinal)
                ORDER BY operation.ordinal
                """
                ),
                {
                    "operations": json.dumps(operations, separators=(",", ":"), sort_keys=True),
                    "counters": json.dumps(counters, separators=(",", ":"), sort_keys=True),
                },
            )
        )
        .mappings()
        .all()
    )
    if len(rows) != len(attempts):
        raise BudgetOperationInvariantError("Provider-ready batch returned an incomplete result")
    for row, (plan, _snapshot) in zip(rows, attempts, strict=True):
        if int(row["matched_count"]) != len(plan.counters):
            raise BudgetCounterFenceChanged("Budget counter fences changed before provider dispatch")
        if int(row["operation_count"]) != 1:
            raise BudgetOperationConflict("Budget attempt already crossed the provider boundary")
        if int(row["counter_count"]) != len(plan.counters) or int(row["event_count"]) != len(plan.counters):
            raise BudgetOperationInvariantError("Provider-ready journal is incomplete")
    return (True,) * len(attempts)


async def mark_budget_operations_provider_started_in_session(
    session: Any,
    *,
    attempts: tuple[tuple[BudgetOperationPlan, dict[str, Any] | None], ...],
) -> tuple[bool, ...]:
    """Durably cross multiple provider boundaries in one bounded transaction."""

    if not attempts or len(attempts) > 500:
        raise ValueError("Provider boundary batch size must be between 1 and 500")
    operation_ids = [plan.operation_id for plan, _snapshot in attempts]
    if len(set(operation_ids)) != len(operation_ids):
        raise ValueError("Provider boundary batch contains duplicate operations")

    payload: list[dict[str, Any]] = []
    for ordinal, (plan, attempt_snapshot) in enumerate(attempts):
        if attempt_snapshot is not None and not isinstance(attempt_snapshot, dict):
            raise ValueError("attempt_snapshot must be a JSON object")
        payload.append(
            {
                "ordinal": ordinal,
                "period_start": plan.period.period_start.isoformat(),
                "operation_id": str(plan.operation_id),
                "redis_epoch": plan.redis_epoch,
                "counter_count": len(plan.counters),
                "attempt_snapshot": attempt_snapshot,
            }
        )

    rows = (
        (
            await session.execute(
                sa.text(
                    """
                WITH input AS MATERIALIZED (
                    SELECT *
                    FROM jsonb_to_recordset(CAST(:attempts AS jsonb)) AS item(
                        ordinal integer,
                        period_start date,
                        operation_id uuid,
                        redis_epoch bigint,
                        counter_count integer,
                        attempt_snapshot jsonb
                    )
                ), authority AS MATERIALIZED (
                    SELECT state, redis_epoch
                    FROM budget_redis_state
                    WHERE singleton_id = 1
                    FOR SHARE
                ), selected AS MATERIALIZED (
                    SELECT operation.period_start, operation.operation_id,
                           operation.state, operation.provider_started_at,
                           operation.attempt_snapshot AS existing_snapshot,
                           input.ordinal, input.redis_epoch, input.counter_count,
                           input.attempt_snapshot
                    FROM budget_operations operation
                    JOIN input USING (period_start, operation_id)
                    FOR UPDATE OF operation
                ), existing_events AS MATERIALIZED (
                    SELECT event.period_start, event.operation_id,
                           count(*)::bigint AS event_count
                    FROM budget_counter_events event
                    JOIN input USING (period_start, operation_id)
                    WHERE event.event_kind = 'reserved'
                    GROUP BY event.period_start, event.operation_id
                ), inserted_events AS (
                    INSERT INTO budget_counter_events (
                        period_start, operation_id, counter_key, redis_epoch,
                        counter_generation, event_kind, reserved_cost_usd
                    )
                    SELECT allocation.period_start, allocation.operation_id,
                           allocation.counter_key, allocation.redis_epoch,
                           allocation.counter_generation, 'reserved',
                           allocation.reserved_cost_usd
                    FROM budget_operation_counters allocation
                    JOIN selected USING (period_start, operation_id)
                    CROSS JOIN authority
                    WHERE selected.state = 'planned'
                      AND authority.state = 'active'
                      AND authority.redis_epoch = selected.redis_epoch
                    ON CONFLICT (period_start, operation_id, counter_key, event_kind) DO NOTHING
                    RETURNING period_start, operation_id
                ), inserted_counts AS MATERIALIZED (
                    SELECT period_start, operation_id, count(*)::bigint AS event_count
                    FROM inserted_events
                    GROUP BY period_start, operation_id
                ), updated AS (
                    UPDATE budget_operations operation
                    SET state = 'reserved',
                        provider_started_at = COALESCE(operation.provider_started_at, now()),
                        attempt_snapshot = COALESCE(
                            operation.attempt_snapshot,
                            selected.attempt_snapshot
                        ),
                        updated_at = now()
                    FROM selected
                    CROSS JOIN authority
                    LEFT JOIN existing_events USING (period_start, operation_id)
                    LEFT JOIN inserted_counts USING (period_start, operation_id)
                    WHERE operation.period_start = selected.period_start
                      AND operation.operation_id = selected.operation_id
                      AND selected.state IN ('planned', 'reserved')
                      AND authority.state = 'active'
                      AND authority.redis_epoch = selected.redis_epoch
                      AND (
                          selected.attempt_snapshot IS NULL
                          OR selected.existing_snapshot IS NULL
                          OR selected.existing_snapshot = selected.attempt_snapshot
                      )
                      AND (
                          (selected.state = 'planned' AND
                           COALESCE(inserted_counts.event_count, 0) = selected.counter_count)
                          OR
                          (selected.state = 'reserved' AND
                           COALESCE(existing_events.event_count, 0) = selected.counter_count)
                      )
                    RETURNING operation.period_start, operation.operation_id,
                              operation.provider_started_at
                )
                SELECT input.ordinal, selected.state AS prior_state,
                       COALESCE(inserted_counts.event_count, 0) AS inserted_events,
                       updated.provider_started_at
                FROM input
                LEFT JOIN selected USING (period_start, operation_id)
                LEFT JOIN inserted_counts USING (period_start, operation_id)
                LEFT JOIN updated USING (period_start, operation_id)
                ORDER BY input.ordinal
                """
                ),
                {"attempts": json.dumps(payload, separators=(",", ":"), sort_keys=True)},
            )
        )
        .mappings()
        .all()
    )
    if len(rows) != len(attempts):
        raise BudgetOperationInvariantError("Provider boundary batch returned an incomplete result")
    for row, (plan, _snapshot) in zip(rows, attempts, strict=True):
        if row["provider_started_at"] is None:
            raise BudgetOperationInvariantError("Provider invocation requires a durably reserved budget operation")
        if row["prior_state"] == "planned" and int(row["inserted_events"]) != len(plan.counters):
            raise BudgetOperationInvariantError("Budget reservation event journal is incomplete")
    return (True,) * len(attempts)


async def mark_budget_operation_proven_no_spend_in_session(
    session: Any,
    *,
    plan: BudgetOperationPlan,
    redis_capacity_returned: bool,
) -> bool:
    """Close a never-invoked attempt; reserved capacity must be reconciled first."""

    result = (
        (
            await session.execute(
                sa.text(
                    """
                WITH selected AS MATERIALIZED (
                    SELECT state, redis_epoch, provider_started_at FROM budget_operations
                    WHERE period_start = :period_start AND operation_id = :operation_id
                    FOR UPDATE
                ), inserted_reserved_events AS (
                    INSERT INTO budget_counter_events (
                        period_start, operation_id, counter_key, redis_epoch,
                        counter_generation, event_kind, reserved_cost_usd
                    )
                    SELECT allocation.period_start, allocation.operation_id,
                           allocation.counter_key, allocation.redis_epoch,
                           allocation.counter_generation, 'reserved',
                           allocation.reserved_cost_usd
                    FROM budget_operation_counters allocation, selected
                    WHERE allocation.period_start = :period_start
                      AND allocation.operation_id = :operation_id
                      AND selected.state = 'planned'
                      AND selected.provider_started_at IS NULL
                      AND :redis_capacity_returned
                    ON CONFLICT (period_start, operation_id, counter_key, event_kind) DO NOTHING
                    RETURNING counter_key
                ), inserted_release_events AS (
                    INSERT INTO budget_counter_events (
                        period_start, operation_id, counter_key, redis_epoch,
                        counter_generation, event_kind, reserved_cost_usd,
                        redis_capacity_returned
                    )
                    SELECT allocation.period_start, allocation.operation_id,
                           allocation.counter_key, allocation.redis_epoch,
                           allocation.counter_generation, 'released',
                           allocation.reserved_cost_usd, :redis_capacity_returned
                    FROM budget_operation_counters allocation, selected
                    WHERE allocation.period_start = :period_start
                      AND allocation.operation_id = :operation_id
                      AND selected.provider_started_at IS NULL
                      AND (
                          selected.state = 'reserved'
                          OR (
                              selected.state = 'planned'
                              AND :redis_capacity_returned
                              AND (SELECT count(*) FROM inserted_reserved_events) = :counter_count
                          )
                      )
                    ON CONFLICT (period_start, operation_id, counter_key, event_kind) DO NOTHING
                    RETURNING counter_key
                ), updated AS (
                    UPDATE budget_operations operation
                    SET state = 'proven_no_spend', outcome_certainty = 'proven_no_spend',
                        released_at = now(), updated_at = now()
                    FROM selected
                    WHERE operation.period_start = :period_start
                      AND operation.operation_id = :operation_id
                      AND selected.state IN ('planned', 'reserved')
                      AND selected.provider_started_at IS NULL
                      AND (
                          (selected.state = 'planned' AND NOT :redis_capacity_returned)
                          OR (
                              selected.state = 'planned'
                              AND (SELECT count(*) FROM inserted_reserved_events) = :counter_count
                              AND (SELECT count(*) FROM inserted_release_events) = :counter_count
                          )
                          OR (
                              selected.state = 'reserved'
                              AND (SELECT count(*) FROM inserted_release_events) = :counter_count
                          )
                      )
                    RETURNING operation.operation_id
                )
                SELECT (SELECT state FROM selected) AS prior_state,
                       (SELECT count(*) FROM inserted_reserved_events) AS inserted_reserved_events,
                       (SELECT count(*) FROM inserted_release_events) AS inserted_release_events,
                       EXISTS (SELECT 1 FROM updated) AS updated
                """
                ),
                {
                    "period_start": plan.period.period_start,
                    "operation_id": plan.operation_id,
                    "redis_capacity_returned": redis_capacity_returned,
                    "counter_count": len(plan.counters),
                },
            )
        )
        .mappings()
        .one()
    )
    if result["prior_state"] == "proven_no_spend":
        return False
    if not result["updated"]:
        raise BudgetOperationInvariantError("Budget operation cannot be proven no-spend")
    if (
        result["prior_state"] == "planned"
        and redis_capacity_returned
        and (
            int(result["inserted_reserved_events"]) != len(plan.counters)
            or int(result["inserted_release_events"]) != len(plan.counters)
        )
    ):
        raise BudgetOperationInvariantError("Budget planned release journal is incomplete")
    if result["prior_state"] == "reserved" and int(result["inserted_release_events"]) != len(plan.counters):
        raise BudgetOperationInvariantError("Budget release event journal is incomplete")
    return True


async def mark_budget_operation_provider_rejected_no_spend_in_session(
    session: Any,
    *,
    plan: BudgetOperationPlan,
    redis_capacity_returned: bool,
) -> bool:
    """Close a provider-started attempt after a definitive no-spend rejection.

    This transition is intentionally separate from
    ``mark_budget_operation_proven_no_spend_in_session``. Reaching the provider
    boundary normally makes spend uncertain, but some provider responses (for
    example an authentication rejection) prove that generation never began.
    The caller must return the Redis reservation before recording this state.
    """

    if not redis_capacity_returned:
        raise BudgetOperationInvariantError("Provider-rejected no-spend requires returned Redis capacity")
    result = (
        (
            await session.execute(
                sa.text(
                    """
                WITH selected AS MATERIALIZED (
                    SELECT state, provider_started_at FROM budget_operations
                    WHERE period_start = :period_start AND operation_id = :operation_id
                    FOR UPDATE
                ), inserted_release_events AS (
                    INSERT INTO budget_counter_events (
                        period_start, operation_id, counter_key, redis_epoch,
                        counter_generation, event_kind, reserved_cost_usd,
                        redis_capacity_returned
                    )
                    SELECT allocation.period_start, allocation.operation_id,
                           allocation.counter_key, allocation.redis_epoch,
                           allocation.counter_generation, 'released',
                           allocation.reserved_cost_usd, TRUE
                    FROM budget_operation_counters allocation, selected
                    WHERE allocation.period_start = :period_start
                      AND allocation.operation_id = :operation_id
                      AND selected.state IN ('reserved', 'recovery_required')
                      AND selected.provider_started_at IS NOT NULL
                    ON CONFLICT (period_start, operation_id, counter_key, event_kind) DO NOTHING
                    RETURNING counter_key
                ), updated AS (
                    UPDATE budget_operations operation
                    SET state = 'proven_no_spend', outcome_certainty = 'proven_no_spend',
                        released_at = now(), updated_at = now()
                    FROM selected
                    WHERE operation.period_start = :period_start
                      AND operation.operation_id = :operation_id
                      AND selected.state IN ('reserved', 'recovery_required')
                      AND selected.provider_started_at IS NOT NULL
                      AND (SELECT count(*) FROM inserted_release_events) = :counter_count
                    RETURNING operation.operation_id
                )
                SELECT (SELECT state FROM selected) AS prior_state,
                       (SELECT count(*) FROM inserted_release_events) AS inserted_release_events,
                       EXISTS (SELECT 1 FROM updated) AS updated
                """
                ),
                {
                    "period_start": plan.period.period_start,
                    "operation_id": plan.operation_id,
                    "counter_count": len(plan.counters),
                },
            )
        )
        .mappings()
        .one()
    )
    if result["prior_state"] == "proven_no_spend":
        return False
    if not result["updated"]:
        raise BudgetOperationInvariantError("Provider-started budget operation cannot be proven no-spend")
    if int(result["inserted_release_events"]) != len(plan.counters):
        raise BudgetOperationInvariantError("Budget provider-rejection release journal is incomplete")
    return True


async def settle_budget_operation_in_session(
    session: Any,
    *,
    plan: BudgetOperationPlan,
    actual_cost_usd: Decimal,
    redis_capacity_returned: bool,
) -> bool:
    """Append actual allocations and settle one provider attempt exactly once."""

    actual = exact_actual_usd(actual_cost_usd)
    result = (
        (
            await session.execute(
                sa.text(
                    """
                WITH selected AS MATERIALIZED (
                    SELECT state FROM budget_operations
                    WHERE period_start = :period_start AND operation_id = :operation_id
                    FOR UPDATE
                ), allocations AS MATERIALIZED (
                    SELECT allocation.counter_key, allocation.counter_generation,
                           allocation.redis_epoch, allocation.reserved_cost_usd
                    FROM budget_operation_counters allocation, selected
                    WHERE allocation.period_start = :period_start
                      AND allocation.operation_id = :operation_id
                      AND selected.state IN ('reserved', 'recovery_required')
                    ORDER BY allocation.counter_key
                    FOR UPDATE OF allocation
                ), updated_allocations AS (
                    UPDATE budget_operation_counters allocation
                    SET actual_cost_usd = :actual_cost_usd
                    FROM allocations source
                    WHERE allocation.period_start = :period_start
                      AND allocation.operation_id = :operation_id
                      AND allocation.counter_key = source.counter_key
                    RETURNING allocation.counter_key
                ), inserted_events AS (
                    INSERT INTO budget_counter_events (
                        period_start, operation_id, counter_key, redis_epoch,
                        counter_generation, event_kind, reserved_cost_usd,
                        actual_cost_usd, redis_capacity_returned
                    )
                    SELECT :period_start, :operation_id, allocation.counter_key,
                           allocation.redis_epoch, allocation.counter_generation,
                           'settled', allocation.reserved_cost_usd, :actual_cost_usd,
                           :redis_capacity_returned
                    FROM allocations allocation
                    ON CONFLICT (period_start, operation_id, counter_key, event_kind) DO NOTHING
                    RETURNING counter_key
                ), updated AS (
                    UPDATE budget_operations operation
                    SET state = 'settled', outcome_certainty = 'billable',
                        actual_cost_usd = :actual_cost_usd,
                        actual_over_reserve = EXISTS (
                            SELECT 1 FROM allocations
                            WHERE :actual_cost_usd > reserved_cost_usd
                        ),
                        settled_at = now(), updated_at = now()
                    FROM selected
                    WHERE operation.period_start = :period_start
                      AND operation.operation_id = :operation_id
                      AND selected.state IN ('reserved', 'recovery_required')
                      AND (SELECT count(*) FROM allocations) = :counter_count
                      AND (SELECT count(*) FROM updated_allocations) = :counter_count
                      AND (SELECT count(*) FROM inserted_events) = :counter_count
                    RETURNING operation.operation_id
                )
                SELECT (SELECT state FROM selected) AS prior_state,
                       (SELECT count(*) FROM allocations) AS allocations,
                       (SELECT count(*) FROM inserted_events) AS inserted_events,
                       EXISTS (SELECT 1 FROM updated) AS updated
                """
                ),
                {
                    "period_start": plan.period.period_start,
                    "operation_id": plan.operation_id,
                    "actual_cost_usd": actual,
                    "redis_capacity_returned": redis_capacity_returned,
                    "counter_count": len(plan.counters),
                },
            )
        )
        .mappings()
        .one()
    )
    if result["prior_state"] == "settled":
        return False
    if not result["updated"] or int(result["allocations"]) != len(plan.counters):
        raise BudgetOperationInvariantError("Budget operation settlement is incomplete")
    if int(result["inserted_events"]) != len(plan.counters):
        raise BudgetOperationInvariantError("Budget settlement event journal is incomplete")
    breached_counter_keys = [
        counter.spec.counter_key for counter in plan.counters if actual > counter.spec.reservation_usd
    ]
    if breached_counter_keys:
        breached = await session.execute(
            sa.text(
                """
                UPDATE budget_monthly_balances
                SET over_limit = TRUE,
                    version = version + 1,
                    updated_at = now()
                WHERE period_start = :period_start
                  AND counter_key = ANY(:counter_keys)
                RETURNING counter_key
                """
            ),
            {
                "period_start": plan.period.period_start,
                "counter_keys": breached_counter_keys,
            },
        )
        if len(breached.scalars().all()) != len(breached_counter_keys):
            raise BudgetOperationInvariantError("Pricing-breach counter hard-stop is incomplete")
    return True


async def mark_budget_operations_redis_reconciled_in_session(
    session: Any,
    *,
    plans: tuple[BudgetOperationPlan, ...],
) -> tuple[bool, ...]:
    """Record Redis reconciliation for a bounded operation batch in one write."""

    if not plans or len(plans) > 500:
        raise ValueError("Redis reconciliation acknowledgement requires 1..500 operations")
    identities = tuple((plan.period.period_start, plan.operation_id) for plan in plans)
    if len(set(identities)) != len(identities):
        raise ValueError("Redis reconciliation acknowledgement operations must be unique")
    requested = [
        {
            "ordinal": ordinal,
            "period_start": plan.period.period_start.isoformat(),
            "operation_id": str(plan.operation_id),
            "counter_count": len(plan.counters),
        }
        for ordinal, plan in enumerate(plans)
    ]

    rows = (
        (
            await session.execute(
                sa.text(
                    """
                WITH requested AS MATERIALIZED (
                    SELECT *
                    FROM jsonb_to_recordset(CAST(:requested AS jsonb)) AS item(
                        ordinal integer,
                        period_start date,
                        operation_id uuid,
                        counter_count integer
                    )
                ), updated AS (
                    UPDATE budget_counter_events event
                    SET redis_capacity_returned = TRUE
                    FROM requested
                    WHERE event.period_start = requested.period_start
                      AND event.operation_id = requested.operation_id
                      AND event.event_kind = 'settled'
                      AND event.redis_capacity_returned = FALSE
                    RETURNING event.period_start, event.operation_id, event.counter_key
                )
                SELECT requested.ordinal,
                       count(event.counter_key) = requested.counter_count
                           AND COALESCE(
                               bool_and(
                                   event.redis_capacity_returned
                                   OR updated.counter_key IS NOT NULL
                               ),
                               FALSE
                           ) AS reconciled
                FROM requested
                LEFT JOIN budget_counter_events event
                  ON event.period_start = requested.period_start
                 AND event.operation_id = requested.operation_id
                 AND event.event_kind = 'settled'
                LEFT JOIN updated
                  ON updated.period_start = event.period_start
                 AND updated.operation_id = event.operation_id
                 AND updated.counter_key = event.counter_key
                GROUP BY requested.ordinal, requested.counter_count
                ORDER BY requested.ordinal
                """
                ),
                {"requested": json.dumps(requested, separators=(",", ":"))},
            )
        )
        .mappings()
        .all()
    )
    if len(rows) != len(plans) or [int(row["ordinal"]) for row in rows] != list(range(len(plans))):
        raise BudgetOperationInvariantError("Redis reconciliation acknowledgement batch is incomplete")
    return tuple(bool(row["reconciled"]) for row in rows)


async def mark_budget_operation_redis_reconciled_in_session(
    session: Any,
    *,
    plan: BudgetOperationPlan,
) -> bool:
    """Record that unused escrow was returned after durable settlement."""

    return (await mark_budget_operations_redis_reconciled_in_session(session, plans=(plan,)))[0]


__all__ = [
    "BudgetAdmissionDenied",
    "BudgetAdmissionUnavailable",
    "BudgetCounterFenceChanged",
    "BudgetCounterAuthorityMissing",
    "BudgetCounterFence",
    "BudgetOperationConflict",
    "BudgetOperationInvariantError",
    "BudgetOperationPlan",
    "BudgetOperationAuthorityRequest",
    "bind_budget_operation_authority",
    "insert_budget_operations_provider_ready_in_session",
    "mark_budget_operation_proven_no_spend_in_session",
    "mark_budget_operation_provider_rejected_no_spend_in_session",
    "mark_budget_operation_provider_started_in_session",
    "mark_budget_operations_provider_started_in_session",
    "mark_budget_operation_redis_reconciled_in_session",
    "mark_budget_operations_redis_reconciled_in_session",
    "mark_budget_operation_recovery_required_in_session",
    "mark_budget_operation_reserved_in_session",
    "plan_budget_operation_from_authority_in_session",
    "plan_budget_operations_from_authority_in_session",
    "plan_budget_operation_in_session",
    "refresh_planned_operation_grant_watermarks_in_session",
    "settle_budget_operation_in_session",
]


async def release_expired_budget_operations_in_session(session: Any, *, limit: int = 100) -> int:
    """Release reservations whose operation died before it could settle.

    A reservation is charged against the cap the moment it is taken and is only
    given back by a settle or a release. An operation that dies in between -
    a deploy, a lost process, a Redis blip during admission - leaves its
    reservation charged for the rest of the period. Reservations carry an
    expiry for exactly this reason, but nothing acted on it.

    Only attempts that provably never reached a provider are released:
    ``provider_started_at`` must be null, so an in-flight call whose settle is
    merely slow is never cancelled underneath it. Capacity is returned to the
    granted pool rather than claimed back from Redis, because whether Redis
    still holds it is not knowable here - the idle sweep settles that question
    by asking Redis directly.
    """

    if limit <= 0 or limit > 500:
        raise ValueError("Expired-operation release limit must be between one and 500")
    result = await session.execute(
        sa.text(
            """
            WITH selected AS MATERIALIZED (
                SELECT operation.period_start, operation.operation_id
                FROM budget_operations operation
                WHERE operation.state IN ('reserved', 'recovery_required')
                  AND operation.provider_started_at IS NULL
                  AND operation.expires_at < now()
                ORDER BY operation.expires_at
                FOR UPDATE SKIP LOCKED
                LIMIT :limit
            ), inserted_release_events AS (
                INSERT INTO budget_counter_events (
                    period_start, operation_id, counter_key, redis_epoch,
                    counter_generation, event_kind, reserved_cost_usd,
                    redis_capacity_returned
                )
                SELECT allocation.period_start, allocation.operation_id,
                       allocation.counter_key, allocation.redis_epoch,
                       allocation.counter_generation, 'released',
                       allocation.reserved_cost_usd, TRUE
                FROM budget_operation_counters allocation
                JOIN selected ON selected.period_start = allocation.period_start
                             AND selected.operation_id = allocation.operation_id
                RETURNING operation_id
            )
            UPDATE budget_operations operation
            SET state = 'proven_no_spend', outcome_certainty = 'proven_no_spend',
                released_at = now(), updated_at = now()
            FROM selected
            WHERE operation.period_start = selected.period_start
              AND operation.operation_id = selected.operation_id
              AND EXISTS (
                  SELECT 1 FROM inserted_release_events released
                  WHERE released.operation_id = operation.operation_id
              )
            RETURNING operation.operation_id
            """
        ),
        {"limit": limit},
    )
    return len(result.mappings().all())
