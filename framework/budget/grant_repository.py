"""Bounded PostgreSQL authority for Redis budget-capacity grants.

Ordinary provider attempts never call this repository. The bounded cold/refill
path locks at most sixteen monthly balance rows in canonical counter order,
folds only events after each durable watermark, and issues idempotent grants.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
import hashlib
import json
from typing import Any
import uuid

import sqlalchemy as sa

from config.settings import AGENTFLOW_BUDGET_STATEMENT_TIMEOUT_MS
from framework.billing.llm_usage_outbox import CURRENT_ACCOUNTING_CONTRACT_VERSION
from framework.budget.context import BudgetContext
from framework.budget.grants import (
    BudgetCounterEventFold,
    BudgetCounterFunding,
    BudgetGrantInvariantError,
    CapacityGrantIntent,
    exact_actual_usd,
    fold_counter_events,
    issue_capacity_grant,
)
from framework.budget.identity import (
    MAX_BUDGET_COUNTERS_PER_OPERATION,
    BudgetCounterSpec,
    TenantShardIdentity,
    canonical_budget_subject_key,
    canonical_budget_subject_key_for,
    canonical_reporting_lineage_key,
    validate_counter_set,
)
from framework.budget.policy import exact_usd


def budget_policy_fingerprint(
    *,
    policy_id: str,
    policy_version: int,
    policy_digest: str,
    spec: BudgetCounterSpec,
) -> str:
    """Fence one materialized counter to the exact effective policy."""

    if not policy_id or policy_id != policy_id.strip() or policy_version <= 0:
        raise ValueError("Budget policy identity must be normalized and positive")
    if len(policy_digest) != 64 or any(character not in "0123456789abcdef" for character in policy_digest):
        raise ValueError("policy_digest must be a lowercase SHA-256 digest")
    payload = [
        policy_id,
        policy_version,
        policy_digest,
        spec.counter_key,
        format(spec.monthly_cap_usd, "f"),
    ]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class ProvisionedCounter:
    counter_key: str
    counter_generation: int
    policy_fingerprint: str
    monthly_cap_usd: Decimal


@dataclass(frozen=True, slots=True)
class CapacityGrantRecord:
    grant_id: uuid.UUID
    intent: CapacityGrantIntent


@dataclass(frozen=True, slots=True)
class BudgetRecoveryBatch:
    recovery_generation: int
    retained_balance_count: int
    remaining_balance_count: int


@dataclass(frozen=True, slots=True)
class BudgetRecoveryNamespace:
    period_start: date
    subject_key: str
    counter_keys: tuple[str, ...]
    redis_epoch: int


@dataclass(frozen=True, slots=True)
class BudgetRecoveryProgress:
    redis_epoch: int
    recovery_generation: int
    state: str
    stale_recovery_balance_count: int
    unpublished_balance_count: int
    stale_grant_count: int
    pending_event_count: int
    retained_balance_count: int


class BudgetCountersNotProvisionedError(RuntimeError):
    """The steady-state counter fence is absent or no longer matches policy."""


def _money(value: object) -> Decimal:
    try:
        return exact_usd(Decimal(str(value or 0)))
    except (ArithmeticError, ValueError) as exc:
        raise BudgetGrantInvariantError("Budget accounting produced invalid money") from exc


def _actual_money(value: object) -> Decimal:
    try:
        return exact_actual_usd(Decimal(str(value if value is not None else 0)))
    except (ArithmeticError, ValueError) as exc:
        raise BudgetGrantInvariantError("Budget accounting produced an invalid actual cost") from exc


async def _set_statement_timeout(session: Any) -> None:
    await session.execute(
        sa.text("SELECT set_config('statement_timeout', :timeout, true)"),
        {"timeout": f"{AGENTFLOW_BUDGET_STATEMENT_TIMEOUT_MS}ms"},
    )


async def provision_budget_counters_in_session(
    session: Any,
    *,
    period_start: date,
    budget_context: BudgetContext,
    counter_specs: tuple[BudgetCounterSpec, ...],
    policy_id: str,
    policy_version: int,
    policy_digest: str,
) -> tuple[ProvisionedCounter, ...]:
    """Materialize a bounded effective policy and fence changed counters."""

    ordered = validate_counter_set(counter_specs)
    primary_subject_key = canonical_budget_subject_key(budget_context)
    if any(spec.subject_key != primary_subject_key for spec in ordered):
        raise ValueError("Budget counters must match the trusted primary subject")
    attribution = budget_context.effective_attribution_subject
    attribution_key = canonical_budget_subject_key_for(
        attribution,
        context_provider=budget_context.provider,
    )
    lineage_key = canonical_reporting_lineage_key(budget_context)
    subjects = {
        primary_subject_key: {
            "subject_key": primary_subject_key,
            "provider": budget_context.funder_subject.provider,
            "subject_type": budget_context.funder_subject.subject_type,
            "subject_id": budget_context.funder_subject.subject_id,
        },
        attribution_key: {
            "subject_key": attribution_key,
            "provider": attribution.provider,
            "subject_type": attribution.subject_type,
            "subject_id": attribution.subject_id,
        },
    }
    for lineage_subject in budget_context.reporting_lineage:
        lineage_subject_key = canonical_budget_subject_key_for(
            lineage_subject,
            context_provider=budget_context.provider,
        )
        subjects[lineage_subject_key] = {
            "subject_key": lineage_subject_key,
            "provider": lineage_subject.provider,
            "subject_type": lineage_subject.subject_type,
            "subject_id": lineage_subject.subject_id,
        }
    dimension_sets = {
        spec.dimension_set_key: {
            "dimension_set_key": spec.dimension_set_key,
            "dimensions": dict(spec.dimensions),
        }
        for spec in ordered
    }
    dimension_members = [
        {
            "dimension_set_key": spec.dimension_set_key,
            "dimension_name": name,
            "dimension_value": value,
        }
        for spec in ordered
        for name, value in spec.dimensions
    ]
    counters = [
        {
            "counter_key": spec.counter_key,
            "subject_key": spec.subject_key,
            "counter_kind": spec.counter_kind,
            "dimension_set_key": spec.dimension_set_key,
            "monthly_cap_usd": format(spec.monthly_cap_usd, "f"),
            "policy_fingerprint": budget_policy_fingerprint(
                policy_id=policy_id,
                policy_version=policy_version,
                policy_digest=policy_digest,
                spec=spec,
            ),
        }
        for spec in ordered
    ]
    await _set_statement_timeout(session)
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
        {"rows": json.dumps(list(subjects.values()), separators=(",", ":"))},
    )
    lineage_document = [
        lineage.model_dump(mode="json", by_alias=True, exclude={"display_name"})
        for lineage in budget_context.reporting_lineage
    ]
    await session.execute(
        sa.text(
            """
            INSERT INTO budget_reporting_lineages (
                lineage_key, schema_version, lineage_document
            ) VALUES (
                :lineage_key, 1, CAST(:lineage_document AS jsonb)
            )
            ON CONFLICT (lineage_key) DO NOTHING
            """
        ),
        {
            "lineage_key": lineage_key,
            "lineage_document": json.dumps(lineage_document, separators=(",", ":"), sort_keys=True),
        },
    )
    if budget_context.reporting_lineage:
        await session.execute(
            sa.text(
                """
                WITH rows AS (
                    SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS item(
                        ordinal smallint, provider text, subject_type text, subject_id text
                    )
                )
                INSERT INTO budget_reporting_lineage_members (
                    lineage_key, ordinal, provider, subject_type, subject_id
                )
                SELECT :lineage_key, ordinal, provider, subject_type, subject_id
                FROM rows
                ON CONFLICT (lineage_key, ordinal) DO NOTHING
                """
            ),
            {
                "lineage_key": lineage_key,
                "rows": json.dumps(
                    [
                        {
                            "ordinal": ordinal,
                            "provider": lineage.provider,
                            "subject_type": lineage.subject_type,
                            "subject_id": lineage.subject_id,
                        }
                        for ordinal, lineage in enumerate(budget_context.reporting_lineage)
                    ],
                    separators=(",", ":"),
                ),
            },
        )
    await session.execute(
        sa.text(
            """
            WITH rows AS (
                SELECT dimension_set_key, dimensions
                FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS item(
                    dimension_set_key text, dimensions jsonb
                )
            )
            INSERT INTO budget_dimension_sets (dimension_set_key, schema_version, dimensions)
            SELECT dimension_set_key, 1, dimensions FROM rows
            ON CONFLICT (dimension_set_key) DO NOTHING
            """
        ),
        {"rows": json.dumps(list(dimension_sets.values()), separators=(",", ":"))},
    )
    if dimension_members:
        await session.execute(
            sa.text(
                """
                WITH rows AS (
                    SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS item(
                        dimension_set_key text, dimension_name text, dimension_value text
                    )
                )
                INSERT INTO budget_dimension_set_members (
                    dimension_set_key, dimension_name, dimension_value
                )
                SELECT dimension_set_key, dimension_name, dimension_value FROM rows
                ON CONFLICT (dimension_set_key, dimension_name) DO NOTHING
                """
            ),
            {"rows": json.dumps(dimension_members, separators=(",", ":"))},
        )
    await session.execute(
        sa.text(
            """
            WITH rows AS MATERIALIZED (
                SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS item(
                    counter_key text, subject_key text, counter_kind text,
                    dimension_set_key text, monthly_cap_usd numeric, policy_fingerprint text
                )
            ), matched_usage AS MATERIALIZED (
                SELECT row.counter_key,
                       event.id,
                       event.total_cost_usd,
                       event.accounting_contract_version
                FROM rows row
                LEFT JOIN llm_usage_events event
                 ON event.budget_period_start = :period_start
                 AND event.budget_subject_key = row.subject_key
                 AND event.budget_operation_id IS NULL
                 AND NOT EXISTS (
                    SELECT 1
                    FROM budget_dimension_set_members member
                    WHERE member.dimension_set_key = row.dimension_set_key
                      AND CASE member.dimension_name
                            WHEN 'user_id' THEN event.user_id
                            WHEN 'requested_model' THEN event.requested_model_name
                            WHEN 'resolved_model' THEN event.resolved_model_name
                            WHEN 'provider' THEN event.provider
                            WHEN 'operation' THEN event.operation_name
                            WHEN 'service_tier' THEN event.service_tier
                            WHEN 'agent_id' THEN event.agent_id
                            ELSE NULL
                          END IS DISTINCT FROM member.dimension_value
                 )
            ), adjustment_totals AS MATERIALIZED (
                SELECT usage.counter_key,
                       adjustment.usage_event_id,
                       sum(adjustment.amount_usd) AS total_cost_usd
                FROM llm_usage_adjustments adjustment
                JOIN matched_usage usage ON usage.id = adjustment.usage_event_id
                GROUP BY usage.counter_key, adjustment.usage_event_id
            ), seeded_usage AS MATERIALIZED (
                SELECT row.counter_key,
                       COALESCE(
                           sum(usage.total_cost_usd + COALESCE(adjustments.total_cost_usd, 0)) FILTER (
                               WHERE usage.accounting_contract_version = :accounting_contract_version
                           ),
                           0
                       ) AS committed_cost_usd,
                       count(usage.id)::bigint AS request_count
                FROM rows row
                LEFT JOIN matched_usage usage ON usage.counter_key = row.counter_key
                LEFT JOIN adjustment_totals adjustments
                  ON adjustments.counter_key = usage.counter_key
                 AND adjustments.usage_event_id = usage.id
                GROUP BY row.counter_key
            )
            INSERT INTO budget_monthly_balances (
                period_start, counter_key, subject_key, counter_kind,
                dimension_set_key, monthly_cap_usd, policy_fingerprint,
                committed_cost_usd, request_count, over_limit,
                redis_recovery_generation
            )
            SELECT :period_start, counter_key, subject_key, counter_kind,
                   dimension_set_key, monthly_cap_usd, policy_fingerprint,
                   usage.committed_cost_usd, usage.request_count,
                   usage.committed_cost_usd > monthly_cap_usd,
                   authority.recovery_generation
            FROM rows
            JOIN seeded_usage usage USING (counter_key)
            CROSS JOIN budget_redis_state authority
            WHERE authority.singleton_id = 1
            ON CONFLICT (period_start, counter_key) DO UPDATE SET
                monthly_cap_usd = EXCLUDED.monthly_cap_usd,
                policy_fingerprint = EXCLUDED.policy_fingerprint,
                counter_generation = budget_monthly_balances.counter_generation + 1,
                retained_recovery_usd = budget_monthly_balances.retained_recovery_usd
                    + budget_monthly_balances.outstanding_granted_usd,
                outstanding_granted_usd = 0,
                over_limit = (
                    budget_monthly_balances.committed_cost_usd
                    + budget_monthly_balances.unsettled_reserved_usd
                    + budget_monthly_balances.outstanding_granted_usd
                    + budget_monthly_balances.retained_recovery_usd
                ) > EXCLUDED.monthly_cap_usd,
                version = budget_monthly_balances.version + 1,
                updated_at = now()
            WHERE budget_monthly_balances.policy_fingerprint <> EXCLUDED.policy_fingerprint
               OR budget_monthly_balances.monthly_cap_usd <> EXCLUDED.monthly_cap_usd
            """
        ),
        {
            "rows": json.dumps(counters, separators=(",", ":")),
            "period_start": period_start,
            "accounting_contract_version": CURRENT_ACCOUNTING_CONTRACT_VERSION,
        },
    )
    rows = (
        (
            await session.execute(
                sa.text(
                    """
                    SELECT counter_key, subject_key, counter_kind, dimension_set_key,
                           counter_generation, policy_fingerprint, monthly_cap_usd
                    FROM budget_monthly_balances
                    WHERE period_start = :period_start AND counter_key = ANY(:counter_keys)
                    ORDER BY counter_key
                    """
                ),
                {"period_start": period_start, "counter_keys": [spec.counter_key for spec in ordered]},
            )
        )
        .mappings()
        .all()
    )
    if len(rows) != len(ordered):
        raise BudgetGrantInvariantError("Every effective counter must be materialized")
    expected = {spec.counter_key: spec for spec in ordered}
    provisioned: list[ProvisionedCounter] = []
    for row in rows:
        key = str(row["counter_key"])
        spec = expected[key]
        fingerprint = budget_policy_fingerprint(
            policy_id=policy_id,
            policy_version=policy_version,
            policy_digest=policy_digest,
            spec=spec,
        )
        if (
            str(row["subject_key"]) != spec.subject_key
            or str(row["counter_kind"]) != spec.counter_kind
            or str(row["dimension_set_key"]) != spec.dimension_set_key
            or _money(row["monthly_cap_usd"]) != spec.monthly_cap_usd
            or str(row["policy_fingerprint"]) != fingerprint
        ):
            raise BudgetGrantInvariantError("Materialized budget counter does not match effective policy")
        provisioned.append(
            ProvisionedCounter(
                counter_key=key,
                counter_generation=int(row["counter_generation"]),
                policy_fingerprint=fingerprint,
                monthly_cap_usd=spec.monthly_cap_usd,
            )
        )
    return tuple(provisioned)


async def load_budget_counter_fences_in_session(
    session: Any,
    *,
    period_start: date,
    counter_specs: tuple[BudgetCounterSpec, ...],
    policy_id: str,
    policy_version: int,
    policy_digest: str,
) -> tuple[ProvisionedCounter, ...]:
    """Read current counter fences without any steady-state writes or locks."""

    ordered = validate_counter_set(counter_specs)
    rows = (
        (
            await session.execute(
                sa.text(
                    """
                    SELECT counter_key, subject_key, counter_kind, dimension_set_key,
                           counter_generation, policy_fingerprint, monthly_cap_usd,
                           over_limit
                    FROM budget_monthly_balances
                    WHERE period_start = :period_start
                      AND counter_key = ANY(:counter_keys)
                    ORDER BY counter_key
                    """
                ),
                {
                    "period_start": period_start,
                    "counter_keys": [spec.counter_key for spec in ordered],
                },
            )
        )
        .mappings()
        .all()
    )
    if len(rows) != len(ordered):
        raise BudgetCountersNotProvisionedError("An effective budget counter is not provisioned")
    expected = {spec.counter_key: spec for spec in ordered}
    fences: list[ProvisionedCounter] = []
    for row in rows:
        key = str(row["counter_key"])
        spec = expected.get(key)
        if spec is None:
            raise BudgetCountersNotProvisionedError("Budget counter identity changed")
        fingerprint = budget_policy_fingerprint(
            policy_id=policy_id,
            policy_version=policy_version,
            policy_digest=policy_digest,
            spec=spec,
        )
        if (
            str(row["subject_key"]) != spec.subject_key
            or str(row["counter_kind"]) != spec.counter_kind
            or str(row["dimension_set_key"]) != spec.dimension_set_key
            or _money(row["monthly_cap_usd"]) != spec.monthly_cap_usd
            or str(row["policy_fingerprint"]) != fingerprint
        ):
            raise BudgetCountersNotProvisionedError("Budget counter policy fence changed")
        if bool(row["over_limit"]):
            raise BudgetGrantInvariantError("An applicable budget counter is over its hard limit")
        fences.append(
            ProvisionedCounter(
                counter_key=key,
                counter_generation=int(row["counter_generation"]),
                policy_fingerprint=fingerprint,
                monthly_cap_usd=spec.monthly_cap_usd,
            )
        )
    return tuple(fences)


async def get_active_budget_redis_epoch_in_session(session: Any) -> int:
    """Read the PostgreSQL-authorized Redis epoch without locking it."""

    row = (
        (
            await session.execute(
                sa.text(
                    """
                    SELECT schema.state AS schema_state, redis.state AS redis_state,
                           redis.redis_epoch
                    FROM budget_schema_state schema
                    CROSS JOIN budget_redis_state redis
                    WHERE schema.singleton_id = 1 AND redis.singleton_id = 1
                    """
                )
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None or row["schema_state"] != "active" or row["redis_state"] != "active":
        raise BudgetGrantInvariantError("Canonical budget admission is not active")
    return int(row["redis_epoch"])


def _grant_from_row(row: Any) -> CapacityGrantRecord:
    return CapacityGrantRecord(
        grant_id=row["grant_id"],
        intent=CapacityGrantIntent(
            refill_id=row["refill_id"],
            period_start=row["period_start"],
            counter_key=str(row["counter_key"]),
            counter_generation=int(row["counter_generation"]),
            policy_fingerprint=str(row["policy_fingerprint"]),
            redis_epoch=int(row["redis_epoch"]),
            grant_sequence=int(row["grant_sequence"]),
            settlement_watermark=int(row["settlement_watermark"]),
            capacity_usd=_money(row["capacity_usd"]),
            proof_digest=str(row["proof_digest"]),
            expires_at=row["expires_at"],
        ),
    )


async def issue_capacity_grants_in_session(
    session: Any,
    *,
    shard: TenantShardIdentity,
    period_start: date,
    refill_id: uuid.UUID,
    requested_usd_by_counter: dict[str, Decimal],
    expires_at: datetime,
) -> tuple[CapacityGrantRecord, ...]:
    """Fold bounded new events and issue one idempotent grant per counter."""

    if not requested_usd_by_counter or len(requested_usd_by_counter) > MAX_BUDGET_COUNTERS_PER_OPERATION:
        raise ValueError("Budget refill requires between one and sixteen counters")
    counter_keys = tuple(sorted(requested_usd_by_counter))
    if len(counter_keys) != len(set(counter_keys)) or any(len(key) != 64 for key in counter_keys):
        raise ValueError("Budget refill counter keys must be unique canonical digests")
    requested = {key: exact_usd(requested_usd_by_counter[key]) for key in counter_keys}
    if any(amount <= 0 for amount in requested.values()):
        raise ValueError("Budget refill requests must be positive")
    if expires_at.tzinfo is None or expires_at.utcoffset() is None:
        raise ValueError("expires_at must be timezone-aware")
    await _set_statement_timeout(session)
    authority = (
        (
            await session.execute(
                sa.text(
                    """
                    SELECT schema.state AS schema_state, redis.redis_epoch,
                           redis.state AS redis_state
                    FROM budget_schema_state schema
                    CROSS JOIN budget_redis_state redis
                    WHERE schema.singleton_id = 1 AND redis.singleton_id = 1
                    FOR UPDATE OF redis
                    """
                )
            )
        )
        .mappings()
        .one_or_none()
    )
    if authority is None or authority["schema_state"] != "active":
        raise BudgetGrantInvariantError("Canonical budget schema is not active")
    if authority["redis_state"] != "active":
        raise BudgetGrantInvariantError("Redis budget admission is fenced during recovery")
    redis_epoch = int(authority["redis_epoch"])
    balances = (
        (
            await session.execute(
                sa.text(
                    """
                    SELECT period_start, counter_key, monthly_cap_usd, committed_cost_usd,
                           unsettled_reserved_usd, outstanding_granted_usd,
                           retained_recovery_usd, counter_generation, policy_fingerprint,
                           settlement_watermark, next_grant_sequence, request_count
                    FROM budget_monthly_balances
                    WHERE period_start = :period_start AND counter_key = ANY(:counter_keys)
                    ORDER BY counter_key
                    FOR UPDATE
                    """
                ),
                {"period_start": period_start, "counter_keys": list(counter_keys)},
            )
        )
        .mappings()
        .all()
    )
    if tuple(str(row["counter_key"]) for row in balances) != counter_keys:
        raise BudgetGrantInvariantError("Every refill counter must be provisioned")
    existing_rows = (
        (
            await session.execute(
                sa.text(
                    """
                    SELECT capacity_grant.*
                    FROM budget_capacity_grants capacity_grant
                    JOIN budget_monthly_balances balance
                      ON balance.period_start = capacity_grant.period_start
                     AND balance.counter_key = capacity_grant.counter_key
                     AND balance.counter_generation = capacity_grant.counter_generation
                    WHERE capacity_grant.period_start = :period_start
                      AND capacity_grant.refill_id = :refill_id
                      AND capacity_grant.redis_epoch = :redis_epoch
                      AND capacity_grant.counter_key = ANY(:counter_keys)
                    ORDER BY capacity_grant.counter_key
                    """
                ),
                {
                    "period_start": period_start,
                    "refill_id": refill_id,
                    "redis_epoch": redis_epoch,
                    "counter_keys": list(counter_keys),
                },
            )
        )
        .mappings()
        .all()
    )
    if existing_rows:
        if tuple(str(row["counter_key"]) for row in existing_rows) != counter_keys:
            raise BudgetGrantInvariantError("A refill retry found an incomplete durable grant set")
        return tuple(_grant_from_row(row) for row in existing_rows)

    events = (
        (
            await session.execute(
                sa.text(
                    """
                    SELECT event.counter_key, event.settlement_sequence, event.redis_epoch,
                           event.counter_generation, event.event_kind,
                           event.reserved_cost_usd, event.actual_cost_usd,
                           event.redis_capacity_returned
                    FROM budget_counter_events event
                    JOIN budget_monthly_balances balance
                      ON balance.period_start = event.period_start
                     AND balance.counter_key = event.counter_key
                    WHERE event.period_start = :period_start
                      AND event.counter_key = ANY(:counter_keys)
                      AND event.settlement_sequence > balance.settlement_watermark
                    ORDER BY event.counter_key, event.settlement_sequence
                    """
                ),
                {"period_start": period_start, "counter_keys": list(counter_keys)},
            )
        )
        .mappings()
        .all()
    )
    events_by_counter: dict[str, list[BudgetCounterEventFold]] = {key: [] for key in counter_keys}
    for row in events:
        events_by_counter[str(row["counter_key"])].append(
            BudgetCounterEventFold(
                settlement_sequence=int(row["settlement_sequence"]),
                redis_epoch=int(row["redis_epoch"]),
                counter_generation=int(row["counter_generation"]),
                event_kind=str(row["event_kind"]),
                reserved_cost_usd=_money(row["reserved_cost_usd"]),
                actual_cost_usd=(_actual_money(row["actual_cost_usd"]) if row["actual_cost_usd"] is not None else None),
                redis_capacity_returned=bool(row["redis_capacity_returned"]),
            )
        )
    folded_by_counter = {}
    request_count_by_counter = {}
    intents: list[CapacityGrantIntent] = []
    records: list[CapacityGrantRecord] = []
    for row in balances:
        key = str(row["counter_key"])
        folded = fold_counter_events(
            BudgetCounterFunding(
                shard=shard,
                period_start=period_start,
                counter_key=key,
                counter_generation=int(row["counter_generation"]),
                policy_fingerprint=str(row["policy_fingerprint"]),
                redis_epoch=redis_epoch,
                next_grant_sequence=int(row["next_grant_sequence"]),
                settlement_watermark=int(row["settlement_watermark"]),
                monthly_cap_usd=_money(row["monthly_cap_usd"]),
                committed_actual_usd=_actual_money(row["committed_cost_usd"]),
                unsettled_reserved_usd=_money(row["unsettled_reserved_usd"]),
                outstanding_granted_usd=_money(row["outstanding_granted_usd"]),
                retained_recovery_usd=_money(row["retained_recovery_usd"]),
            ),
            tuple(events_by_counter[key]),
        )
        intent = issue_capacity_grant(
            folded.funding,
            refill_id=refill_id,
            requested_usd=requested[key],
            expires_at=expires_at,
        )
        folded_by_counter[key] = folded.funding
        request_count_by_counter[key] = int(row["request_count"]) + folded.settled_request_count
        intents.append(intent)
        records.append(CapacityGrantRecord(grant_id=uuid.uuid4(), intent=intent))

    await session.execute(
        sa.text(
            """
            UPDATE budget_monthly_balances
            SET committed_cost_usd = :committed_cost_usd,
                unsettled_reserved_usd = :unsettled_reserved_usd,
                outstanding_granted_usd = CAST(:outstanding_granted_usd AS NUMERIC(20, 8))
                    + CAST(:new_grant_usd AS NUMERIC(20, 8)),
                retained_recovery_usd = :retained_recovery_usd,
                settlement_watermark = :settlement_watermark,
                next_grant_sequence = next_grant_sequence + 1,
                request_count = :request_count,
                over_limit = :over_limit,
                version = version + 1,
                updated_at = now()
            WHERE period_start = :period_start AND counter_key = :counter_key
            """
        ),
        [
            {
                "period_start": period_start,
                "counter_key": intent.counter_key,
                "committed_cost_usd": folded_by_counter[intent.counter_key].committed_actual_usd,
                "unsettled_reserved_usd": folded_by_counter[intent.counter_key].unsettled_reserved_usd,
                "outstanding_granted_usd": folded_by_counter[intent.counter_key].outstanding_granted_usd,
                "new_grant_usd": intent.capacity_usd,
                "retained_recovery_usd": folded_by_counter[intent.counter_key].retained_recovery_usd,
                "settlement_watermark": intent.settlement_watermark,
                "request_count": request_count_by_counter[intent.counter_key],
                "over_limit": folded_by_counter[intent.counter_key].over_limit,
            }
            for intent in intents
        ],
    )
    await session.execute(
        sa.text(
            """
            INSERT INTO budget_capacity_grants (
                period_start, grant_id, counter_key, counter_generation,
                policy_fingerprint, redis_epoch, refill_id, grant_sequence,
                settlement_watermark, capacity_usd, proof_digest, expires_at
            ) VALUES (
                :period_start, :grant_id, :counter_key, :counter_generation,
                :policy_fingerprint, :redis_epoch, :refill_id, :grant_sequence,
                :settlement_watermark, :capacity_usd, :proof_digest, :expires_at
            )
            """
        ),
        [
            {
                "period_start": record.intent.period_start,
                "grant_id": record.grant_id,
                "counter_key": record.intent.counter_key,
                "counter_generation": record.intent.counter_generation,
                "policy_fingerprint": record.intent.policy_fingerprint,
                "redis_epoch": record.intent.redis_epoch,
                "refill_id": record.intent.refill_id,
                "grant_sequence": record.intent.grant_sequence,
                "settlement_watermark": record.intent.settlement_watermark,
                "capacity_usd": record.intent.capacity_usd,
                "proof_digest": record.intent.proof_digest,
                "expires_at": record.intent.expires_at,
            }
            for record in records
        ],
    )
    return tuple(records)


async def mark_capacity_grants_applied_in_session(
    session: Any,
    *,
    grants: tuple[tuple[date, uuid.UUID], ...],
) -> None:
    """Record successful idempotent Redis application for recovery diagnostics."""

    if not grants:
        return
    rows = [{"period_start": period, "grant_id": grant_id} for period, grant_id in grants]
    result = await session.execute(
        sa.text(
            """
            WITH rows AS (
                SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS item(
                    period_start date, grant_id uuid
                )
            )
            UPDATE budget_capacity_grants capacity_grant
            SET state = 'applied', applied_at = COALESCE(applied_at, now())
            FROM rows
            WHERE capacity_grant.period_start = rows.period_start
              AND capacity_grant.grant_id = rows.grant_id
              AND capacity_grant.state IN ('issued', 'applied')
            RETURNING capacity_grant.grant_id
            """
        ),
        {"rows": json.dumps(rows, default=str, separators=(",", ":"))},
    )
    if len(result.mappings().all()) != len(grants):
        raise BudgetGrantInvariantError("Every applied Redis grant must have a durable PostgreSQL proof")


async def begin_budget_redis_recovery_in_session(session: Any) -> int:
    """Fence admission and advance PostgreSQL authority without scanning balances."""

    await _set_statement_timeout(session)
    row = (
        (
            await session.execute(
                sa.text(
                    """
                    UPDATE budget_redis_state
                    SET state = 'recovering', redis_epoch = redis_epoch + 1,
                        recovery_generation = recovery_generation + 1,
                        recovery_digest = NULL, updated_at = now()
                    WHERE singleton_id = 1 AND state <> 'recovering'
                    RETURNING redis_epoch
                    """
                )
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        current = await session.scalar(
            sa.text("SELECT redis_epoch FROM budget_redis_state WHERE singleton_id = 1 FOR UPDATE")
        )
        if current is None:
            raise BudgetGrantInvariantError("Budget Redis authority row is missing")
        return int(current)
    return int(row["redis_epoch"])


async def retain_budget_grants_for_recovery_batch_in_session(
    session: Any,
    *,
    limit: int = 500,
) -> BudgetRecoveryBatch:
    """Move prior-epoch grants into retained capacity in a bounded, retry-safe batch."""

    if limit <= 0 or limit > 500:
        raise ValueError("Budget recovery batch limit must be between one and 500")
    await _set_statement_timeout(session)
    authority = (
        (
            await session.execute(
                sa.text(
                    """
                    SELECT redis_epoch, recovery_generation, state
                    FROM budget_redis_state
                    WHERE singleton_id = 1
                    """
                )
            )
        )
        .mappings()
        .one_or_none()
    )
    if authority is None or authority["state"] != "recovering":
        raise BudgetGrantInvariantError("Budget Redis recovery is not active")
    recovery_generation = int(authority["recovery_generation"])
    retained_rows = (
        (
            await session.execute(
                sa.text(
                    """
                    WITH pending AS (
                        SELECT period_start, counter_key
                        FROM budget_monthly_balances
                        WHERE redis_recovery_generation < :recovery_generation
                        ORDER BY period_start, counter_key
                        FOR UPDATE SKIP LOCKED
                        LIMIT :limit
                    )
                    UPDATE budget_monthly_balances balance
                    SET retained_recovery_usd = balance.retained_recovery_usd
                            + balance.outstanding_granted_usd,
                        outstanding_granted_usd = 0,
                        redis_recovery_generation = :recovery_generation,
                        version = balance.version + 1,
                        updated_at = now()
                    FROM pending
                    WHERE balance.period_start = pending.period_start
                      AND balance.counter_key = pending.counter_key
                    RETURNING balance.counter_key
                    """
                ),
                {"recovery_generation": recovery_generation, "limit": limit},
            )
        )
        .mappings()
        .all()
    )
    remaining = await session.scalar(
        sa.text(
            """
            SELECT count(*)
            FROM budget_monthly_balances
            WHERE redis_recovery_generation < :recovery_generation
            """
        ),
        {"recovery_generation": recovery_generation},
    )
    return BudgetRecoveryBatch(
        recovery_generation=recovery_generation,
        retained_balance_count=len(retained_rows),
        remaining_balance_count=int(remaining or 0),
    )


async def load_budget_recovery_namespaces_in_session(
    session: Any,
    *,
    limit: int = 500,
) -> tuple[BudgetRecoveryNamespace, ...]:
    """Load a bounded row page of namespaces missing the authoritative Redis epoch."""

    if limit <= 0 or limit > 500:
        raise ValueError("Budget recovery namespace limit must be between one and 500")
    await _set_statement_timeout(session)
    rows = (
        (
            await session.execute(
                sa.text(
                    """
                    SELECT balance.period_start, balance.subject_key, balance.counter_key,
                           authority.redis_epoch
                    FROM budget_monthly_balances balance
                    CROSS JOIN budget_redis_state authority
                    WHERE authority.singleton_id = 1
                      AND balance.published_redis_epoch <> authority.redis_epoch
                    ORDER BY balance.period_start, balance.subject_key, balance.counter_key
                    LIMIT :limit
                    """
                ),
                {"limit": limit},
            )
        )
        .mappings()
        .all()
    )
    grouped: dict[tuple[date, str, int], list[str]] = {}
    for row in rows:
        key = (row["period_start"], str(row["subject_key"]), int(row["redis_epoch"]))
        grouped.setdefault(key, []).append(str(row["counter_key"]))
    return tuple(
        BudgetRecoveryNamespace(
            period_start=period,
            subject_key=subject,
            counter_keys=tuple(counter_keys),
            redis_epoch=epoch,
        )
        for (period, subject, epoch), counter_keys in grouped.items()
    )


async def mark_budget_recovery_namespace_published_in_session(
    session: Any,
    *,
    namespace: BudgetRecoveryNamespace,
) -> int:
    """Acknowledge only rows whose exact PostgreSQL-authorized epoch was published."""

    result = await session.execute(
        sa.text(
            """
            UPDATE budget_monthly_balances balance
            SET published_redis_epoch = :redis_epoch,
                version = balance.version + 1,
                updated_at = now()
            FROM budget_redis_state authority
            WHERE authority.singleton_id = 1
              AND authority.redis_epoch = :redis_epoch
              AND balance.period_start = :period_start
              AND balance.subject_key = :subject_key
              AND balance.counter_key = ANY(:counter_keys)
              AND balance.published_redis_epoch <> :redis_epoch
            RETURNING balance.counter_key
            """
        ),
        {
            "redis_epoch": namespace.redis_epoch,
            "period_start": namespace.period_start,
            "subject_key": namespace.subject_key,
            "counter_keys": list(namespace.counter_keys),
        },
    )
    return len(result.mappings().all())


async def fence_stale_budget_grants_batch_in_session(session: Any, *, limit: int = 500) -> int:
    """Fence replay of old-epoch grant proofs after their namespace epoch is published."""

    if limit <= 0 or limit > 500:
        raise ValueError("Budget grant recovery limit must be between one and 500")
    await _set_statement_timeout(session)
    result = await session.execute(
        sa.text(
            """
            WITH pending AS (
                SELECT capacity_grant.period_start, capacity_grant.grant_id
                FROM budget_capacity_grants capacity_grant
                JOIN budget_monthly_balances balance
                  ON balance.period_start = capacity_grant.period_start
                 AND balance.counter_key = capacity_grant.counter_key
                CROSS JOIN budget_redis_state authority
                WHERE authority.singleton_id = 1 AND authority.state = 'recovering'
                  AND balance.published_redis_epoch = authority.redis_epoch
                  AND capacity_grant.redis_epoch < authority.redis_epoch
                  AND capacity_grant.state IN ('issued', 'applied')
                ORDER BY capacity_grant.period_start, capacity_grant.grant_id
                FOR UPDATE OF capacity_grant SKIP LOCKED
                LIMIT :limit
            )
            UPDATE budget_capacity_grants capacity_grant
            SET state = 'fenced'
            FROM pending
            WHERE capacity_grant.period_start = pending.period_start
              AND capacity_grant.grant_id = pending.grant_id
            RETURNING capacity_grant.grant_id
            """
        ),
        {"limit": limit},
    )
    return len(result.mappings().all())


async def reclaim_retained_budget_capacity_batch_in_session(session: Any, *, limit: int = 500) -> int:
    """Reclaim proven-unconsumed old-epoch capacity after all durable events are folded."""

    if limit <= 0 or limit > 500:
        raise ValueError("Budget retained-capacity recovery limit must be between one and 500")
    await _set_statement_timeout(session)
    result = await session.execute(
        sa.text(
            """
            WITH pending AS (
                SELECT balance.period_start, balance.counter_key
                FROM budget_monthly_balances balance
                CROSS JOIN budget_redis_state authority
                WHERE authority.singleton_id = 1 AND authority.state = 'recovering'
                  AND balance.redis_recovery_generation = authority.recovery_generation
                  AND balance.published_redis_epoch = authority.redis_epoch
                  AND balance.retained_recovery_usd > 0
                  AND NOT EXISTS (
                      SELECT 1 FROM budget_capacity_grants capacity_grant
                      WHERE capacity_grant.period_start = balance.period_start
                        AND capacity_grant.counter_key = balance.counter_key
                        AND capacity_grant.redis_epoch < authority.redis_epoch
                        AND capacity_grant.state IN ('issued', 'applied')
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM budget_counter_events event
                      WHERE event.period_start = balance.period_start
                        AND event.counter_key = balance.counter_key
                        AND event.settlement_sequence > balance.settlement_watermark
                  )
                ORDER BY balance.period_start, balance.counter_key
                FOR UPDATE OF balance SKIP LOCKED
                LIMIT :limit
            )
            UPDATE budget_monthly_balances balance
            SET retained_recovery_usd = 0,
                version = balance.version + 1,
                updated_at = now()
            FROM pending
            WHERE balance.period_start = pending.period_start
              AND balance.counter_key = pending.counter_key
            RETURNING balance.counter_key
            """
        ),
        {"limit": limit},
    )
    return len(result.mappings().all())


async def get_budget_recovery_progress_in_session(session: Any) -> BudgetRecoveryProgress:
    """Return bounded-control counts used to decide whether recovery may activate."""

    row = (
        (
            await session.execute(
                sa.text(
                    """
                    SELECT authority.redis_epoch, authority.recovery_generation, authority.state,
                           (SELECT EXISTS (
                               SELECT 1 FROM budget_monthly_balances candidate
                               WHERE candidate.published_redis_epoch <> authority.redis_epoch
                           )::int) AS unpublished_balance_count,
                           (SELECT EXISTS (
                               SELECT 1 FROM budget_monthly_balances candidate
                               WHERE candidate.redis_recovery_generation
                                   < authority.recovery_generation
                           )::int) AS stale_recovery_balance_count,
                           (SELECT EXISTS (SELECT 1 FROM budget_capacity_grants capacity_grant
                            WHERE capacity_grant.redis_epoch < authority.redis_epoch
                              AND capacity_grant.state IN ('issued', 'applied')))::int
                               AS stale_grant_count,
                           (SELECT EXISTS (SELECT 1 FROM budget_counter_events event
                            JOIN budget_monthly_balances event_balance
                              ON event_balance.period_start = event.period_start
                             AND event_balance.counter_key = event.counter_key
                            WHERE event.settlement_sequence > event_balance.settlement_watermark
                           ))::int AS pending_event_count,
                           (SELECT EXISTS (
                               SELECT 1 FROM budget_monthly_balances candidate
                               WHERE candidate.retained_recovery_usd > 0
                           )::int) AS retained_balance_count
                    FROM budget_redis_state authority
                    WHERE authority.singleton_id = 1
                    """
                )
            )
        )
        .mappings()
        .one()
    )
    return BudgetRecoveryProgress(**{key: int(value) if key != "state" else str(value) for key, value in row.items()})


async def activate_budget_redis_epoch_in_session(
    session: Any,
    *,
    expected_epoch: int,
    recovery_digest: str,
) -> None:
    """Activate only an epoch already reconstructed and published to Redis."""

    if len(recovery_digest) != 64 or any(character not in "0123456789abcdef" for character in recovery_digest):
        raise ValueError("recovery_digest must be a lowercase SHA-256 digest")
    result = await session.execute(
        sa.text(
            """
            UPDATE budget_redis_state
            SET state = 'active', recovery_digest = :recovery_digest, updated_at = now()
            WHERE singleton_id = 1 AND state = 'recovering' AND redis_epoch = :expected_epoch
              AND NOT EXISTS (
                  SELECT 1
                  FROM budget_monthly_balances balance
                  WHERE balance.redis_recovery_generation < budget_redis_state.recovery_generation
                     OR balance.published_redis_epoch <> budget_redis_state.redis_epoch
                     OR balance.outstanding_granted_usd > 0
                     OR balance.retained_recovery_usd > 0
                     OR EXISTS (
                         SELECT 1 FROM budget_counter_events event
                         WHERE event.period_start = balance.period_start
                           AND event.counter_key = balance.counter_key
                           AND event.settlement_sequence > balance.settlement_watermark
                     )
              )
              AND NOT EXISTS (
                  SELECT 1 FROM budget_capacity_grants capacity_grant
                  WHERE capacity_grant.redis_epoch < budget_redis_state.redis_epoch
                    AND capacity_grant.state IN ('issued', 'applied')
              )
            RETURNING redis_epoch
            """
        ),
        {"expected_epoch": expected_epoch, "recovery_digest": recovery_digest},
    )
    if result.scalar_one_or_none() is None:
        raise BudgetGrantInvariantError("Budget Redis epoch changed before activation")


__all__ = [
    "CapacityGrantRecord",
    "BudgetRecoveryBatch",
    "BudgetRecoveryNamespace",
    "BudgetRecoveryProgress",
    "BudgetCountersNotProvisionedError",
    "ProvisionedCounter",
    "activate_budget_redis_epoch_in_session",
    "begin_budget_redis_recovery_in_session",
    "budget_policy_fingerprint",
    "issue_capacity_grants_in_session",
    "get_active_budget_redis_epoch_in_session",
    "get_budget_recovery_progress_in_session",
    "load_budget_recovery_namespaces_in_session",
    "load_budget_counter_fences_in_session",
    "mark_capacity_grants_applied_in_session",
    "mark_budget_recovery_namespace_published_in_session",
    "provision_budget_counters_in_session",
    "retain_budget_grants_for_recovery_batch_in_session",
    "fence_stale_budget_grants_batch_in_session",
    "reclaim_retained_budget_capacity_batch_in_session",
]


@dataclass(frozen=True, slots=True)
class IdleBudgetCounter:
    """One counter whose lent capacity is provably unused."""

    period_start: date
    counter_key: str
    subject_key: str
    counter_generation: int
    policy_fingerprint: str
    redis_epoch: int
    outstanding_granted_usd: Decimal
    version: int


async def load_idle_granted_counters_in_session(
    session: Any,
    *,
    idle_after: timedelta,
    limit: int = 100,
) -> tuple[IdleBudgetCounter, ...]:
    """Find counters holding lent capacity with nothing in flight and nothing pending.

    Capacity is lent to Redis so admission avoids a round trip, and it stays
    lent until it is spent. A counter that stops being used therefore holds its
    remainder for the rest of the period, which on a small cap is enough to
    refuse every later request. These are the counters whose remainder can be
    taken back: no reservation is outstanding, every durable event is folded, and
    nothing has touched the balance recently, so whatever Redis still holds is
    unused.
    """

    if limit <= 0 or limit > 500:
        raise ValueError("Idle-capacity limit must be between one and 500")
    if idle_after <= timedelta(0):
        raise ValueError("idle_after must be positive")
    await _set_statement_timeout(session)
    rows = (
        (
            await session.execute(
                sa.text(
                    """
                    SELECT balance.period_start, balance.counter_key, balance.subject_key,
                           balance.counter_generation, balance.policy_fingerprint,
                           authority.redis_epoch, balance.outstanding_granted_usd,
                           balance.version
                    FROM budget_monthly_balances balance
                    CROSS JOIN budget_redis_state authority
                    WHERE authority.singleton_id = 1
                      AND authority.state = 'active'
                      AND balance.outstanding_granted_usd > 0
                      -- Every live grant must sit on the epoch now in force.
                      -- Capacity stranded on an older epoch belongs to the
                      -- fence path, which recovers it as retained.
                      AND NOT EXISTS (
                          SELECT 1 FROM budget_capacity_grants stale
                          WHERE stale.period_start = balance.period_start
                            AND stale.counter_key = balance.counter_key
                            AND stale.state IN ('issued', 'applied')
                            AND stale.redis_epoch <> authority.redis_epoch
                      )
                      AND balance.unsettled_reserved_usd = 0
                      AND balance.retained_recovery_usd = 0
                      AND balance.updated_at < now() - make_interval(secs => :idle_seconds)
                      AND NOT EXISTS (
                          SELECT 1 FROM budget_counter_events event
                          WHERE event.period_start = balance.period_start
                            AND event.counter_key = balance.counter_key
                            AND event.settlement_sequence > balance.settlement_watermark
                      )
                    ORDER BY balance.outstanding_granted_usd DESC
                    LIMIT :limit
                    """
                ),
                {"idle_seconds": int(idle_after.total_seconds()), "limit": limit},
            )
        )
        .mappings()
        .all()
    )
    return tuple(
        IdleBudgetCounter(
            period_start=row["period_start"],
            counter_key=row["counter_key"],
            subject_key=row["subject_key"],
            counter_generation=int(row["counter_generation"]),
            policy_fingerprint=row["policy_fingerprint"],
            redis_epoch=int(row["redis_epoch"]),
            outstanding_granted_usd=_money(row["outstanding_granted_usd"]),
            version=int(row["version"]),
        )
        for row in rows
    )


async def return_drained_budget_capacity_in_session(
    session: Any,
    *,
    counter: IdleBudgetCounter,
    drained_usd: Decimal,
) -> bool:
    """Record capacity Redis has already given up, returning it to the cap.

    Only ever called after the drain succeeded, so the capacity is already
    unspendable. The version check makes this a no-op if the counter was used
    again in between: that request refilled from the authority, and its own
    accounting is the truth.
    """

    amount = exact_usd(drained_usd)
    if amount <= 0:
        return False
    if amount > counter.outstanding_granted_usd:
        raise BudgetGrantInvariantError("Drained capacity exceeds the counter's outstanding grant")
    await _set_statement_timeout(session)
    result = await session.execute(
        sa.text(
            """
            UPDATE budget_monthly_balances
            SET outstanding_granted_usd = outstanding_granted_usd - CAST(:amount AS NUMERIC(20, 8)),
                version = version + 1,
                updated_at = now()
            WHERE period_start = :period_start
              AND counter_key = :counter_key
              AND version = :version
              AND outstanding_granted_usd >= CAST(:amount AS NUMERIC(20, 8))
            """
        ),
        {
            "amount": amount,
            "period_start": counter.period_start,
            "counter_key": counter.counter_key,
            "version": counter.version,
        },
    )
    return bool(result.rowcount)
