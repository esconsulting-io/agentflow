"""Tenant-local balance and rollup reads for budget status and reporting."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa

from framework.budget.context import BudgetContext
from framework.budget.identity import canonical_budget_subject_key, canonical_budget_subject_key_for
from framework.budget.policy import exact_usd

if TYPE_CHECKING:
    from framework.extensions.budget_context import BudgetReportingEntitlement

REGISTERED_ROLLUP_SCHEMAS = frozenset(
    {"total", "model", "provider", "operation", "service_tier", "agent", "user", "team"}
)


@dataclass(frozen=True, slots=True)
class BudgetCounterStatus:
    counter_key: str
    counter_kind: str
    monthly_cap_usd: Decimal
    committed_cost_usd: Decimal
    unsettled_reserved_usd: Decimal
    outstanding_granted_usd: Decimal
    retained_recovery_usd: Decimal
    request_count: int
    over_limit: bool

    @property
    def authorized_cost_usd(self) -> Decimal:
        return exact_usd(
            self.committed_cost_usd
            + self.unsettled_reserved_usd
            + self.outstanding_granted_usd
            + self.retained_recovery_usd
        )

    @property
    def remaining_usd(self) -> Decimal:
        return exact_usd(max(self.monthly_cap_usd - self.authorized_cost_usd, Decimal("0")))


@dataclass(frozen=True, slots=True)
class BudgetRollupRow:
    rollup_schema: str
    dimensions: tuple[tuple[str, str], ...]
    total_cost_usd: Decimal
    embedding_cost_usd: Decimal
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    reasoning_tokens: int
    request_count: int


@dataclass(frozen=True, slots=True)
class BudgetLineageRollup:
    provider: str
    subject_type: str
    subject_id: str
    direct_cost_usd: Decimal
    descendant_cost_usd: Decimal
    direct_requests: int
    descendant_requests: int


def _entitlement_predicate(
    *,
    entitlement: BudgetReportingEntitlement,
    budget_context: BudgetContext,
) -> tuple[str, dict[str, object]]:
    if entitlement.mode == "all":
        return "", {}
    attribution_keys = [
        canonical_budget_subject_key_for(subject, context_provider=budget_context.provider)
        for subject in entitlement.attribution_subjects
    ]
    clauses = ["rollup.attribution_subject_key = ANY(:attribution_subject_keys)"]
    params: dict[str, object] = {"attribution_subject_keys": attribution_keys}
    required = entitlement.required_lineage_subject
    if required is not None:
        clauses.append(
            """
            EXISTS (
                SELECT 1 FROM budget_reporting_lineage_members required_member
                WHERE required_member.lineage_key = rollup.lineage_key
                  AND required_member.provider = :required_provider
                  AND required_member.subject_type = :required_subject_type
                  AND required_member.subject_id = :required_subject_id
            )
            """
        )
        params.update(
            {
                "required_provider": required.provider,
                "required_subject_type": required.subject_type,
                "required_subject_id": required.subject_id,
            }
        )
    return " AND " + " AND ".join(clauses), params


async def load_budget_counter_status_in_session(
    session: Any,
    *,
    period_start: date,
    budget_context: BudgetContext,
) -> tuple[BudgetCounterStatus, ...]:
    """Load current hard-stop counters for the trusted context without event scans."""

    subject_key = canonical_budget_subject_key(budget_context)
    rows = (
        (
            await session.execute(
                sa.text(
                    """
                    SELECT counter_key, counter_kind, monthly_cap_usd,
                           committed_cost_usd, unsettled_reserved_usd,
                           outstanding_granted_usd, retained_recovery_usd,
                           request_count, over_limit
                    FROM budget_monthly_balances
                    WHERE period_start = :period_start AND subject_key = :subject_key
                    ORDER BY counter_kind, counter_key
                    """
                ),
                {"period_start": period_start, "subject_key": subject_key},
            )
        )
        .mappings()
        .all()
    )
    return tuple(
        BudgetCounterStatus(
            counter_key=str(row["counter_key"]),
            counter_kind=str(row["counter_kind"]),
            monthly_cap_usd=exact_usd(row["monthly_cap_usd"]),
            committed_cost_usd=exact_usd(row["committed_cost_usd"]),
            unsettled_reserved_usd=exact_usd(row["unsettled_reserved_usd"]),
            outstanding_granted_usd=exact_usd(row["outstanding_granted_usd"]),
            retained_recovery_usd=exact_usd(row["retained_recovery_usd"]),
            request_count=int(row["request_count"]),
            over_limit=bool(row["over_limit"]),
        )
        for row in rows
    )


async def load_budget_rollups_in_session(
    session: Any,
    *,
    since: date,
    before: date,
    schemas: tuple[str, ...],
    entitlement: BudgetReportingEntitlement,
    budget_context: BudgetContext,
    limit: int = 500,
) -> tuple[BudgetRollupRow, ...]:
    """Aggregate registered daily rollups under the caller's current entitlement."""

    if since >= before:
        raise ValueError("Budget rollup range must be non-empty")
    if limit <= 0 or limit > 500:
        raise ValueError("Budget rollup limit must be between 1 and 500")
    requested = tuple(sorted(set(schemas)))
    if not requested or any(schema not in REGISTERED_ROLLUP_SCHEMAS for schema in requested):
        raise ValueError("Budget rollup schemas must be registered")
    entitlement_sql, entitlement_params = _entitlement_predicate(
        entitlement=entitlement,
        budget_context=budget_context,
    )
    rows = (
        (
            await session.execute(
                sa.text(
                    f"""
                    SELECT rollup.rollup_schema, rollup.dimension_set_key,
                           sum(rollup.total_cost_usd) AS total_cost_usd,
                           sum(rollup.embedding_cost_usd) AS embedding_cost_usd,
                           sum(rollup.input_tokens) AS input_tokens,
                           sum(rollup.output_tokens) AS output_tokens,
                           sum(rollup.cached_tokens) AS cached_tokens,
                           sum(rollup.cache_write_tokens) AS cache_write_tokens,
                           sum(rollup.reasoning_tokens) AS reasoning_tokens,
                           sum(rollup.request_count) AS request_count
                    FROM usage_daily_rollups rollup
                    WHERE rollup.usage_day >= :since AND rollup.usage_day < :before
                      AND rollup.rollup_schema = ANY(:schemas)
                      {entitlement_sql}
                    GROUP BY rollup.rollup_schema, rollup.dimension_set_key
                    ORDER BY rollup.rollup_schema, total_cost_usd DESC,
                             rollup.dimension_set_key
                    LIMIT :limit
                    """
                ),
                {
                    "since": since,
                    "before": before,
                    "schemas": list(requested),
                    "limit": limit,
                    **entitlement_params,
                },
            )
        )
        .mappings()
        .all()
    )
    dimension_keys = tuple(sorted({str(row["dimension_set_key"]) for row in rows}))
    dimensions_by_key: dict[str, list[tuple[str, str]]] = {key: [] for key in dimension_keys}
    if dimension_keys:
        dimension_rows = (
            (
                await session.execute(
                    sa.text(
                        """
                        SELECT dimension_set_key, dimension_name, dimension_value
                        FROM budget_dimension_set_members
                        WHERE dimension_set_key = ANY(:dimension_set_keys)
                        ORDER BY dimension_set_key, dimension_name
                        """
                    ),
                    {"dimension_set_keys": list(dimension_keys)},
                )
            )
            .mappings()
            .all()
        )
        for row in dimension_rows:
            dimensions_by_key[str(row["dimension_set_key"])].append(
                (str(row["dimension_name"]), str(row["dimension_value"]))
            )
    return tuple(
        BudgetRollupRow(
            rollup_schema=str(row["rollup_schema"]),
            dimensions=tuple(dimensions_by_key[str(row["dimension_set_key"])]),
            total_cost_usd=exact_usd(row["total_cost_usd"]),
            embedding_cost_usd=exact_usd(row["embedding_cost_usd"]),
            input_tokens=int(row["input_tokens"]),
            output_tokens=int(row["output_tokens"]),
            cached_tokens=int(row["cached_tokens"]),
            cache_write_tokens=int(row["cache_write_tokens"]),
            reasoning_tokens=int(row["reasoning_tokens"]),
            request_count=int(row["request_count"]),
        )
        for row in rows
    )


async def load_budget_lineage_rollups_in_session(
    session: Any,
    *,
    since: date,
    before: date,
    entitlement: BudgetReportingEntitlement,
    budget_context: BudgetContext,
) -> tuple[BudgetLineageRollup, ...]:
    """Aggregate direct/descendant totals using attribution identity, never primary pool identity."""

    entitlement_sql, entitlement_params = _entitlement_predicate(
        entitlement=entitlement,
        budget_context=budget_context,
    )
    rows = (
        (
            await session.execute(
                sa.text(
                    f"""
                    SELECT member.provider, member.subject_type, member.subject_id,
                           sum(rollup.total_cost_usd) FILTER (
                               WHERE rollup.attribution_subject_key = lineage_subject.subject_key
                           ) AS direct_cost_usd,
                           sum(rollup.total_cost_usd) FILTER (
                               WHERE rollup.attribution_subject_key <> lineage_subject.subject_key
                           ) AS descendant_cost_usd,
                           sum(rollup.request_count) FILTER (
                               WHERE rollup.attribution_subject_key = lineage_subject.subject_key
                           ) AS direct_requests,
                           sum(rollup.request_count) FILTER (
                               WHERE rollup.attribution_subject_key <> lineage_subject.subject_key
                           ) AS descendant_requests
                    FROM usage_daily_rollups rollup
                    JOIN budget_reporting_lineage_members member
                      ON member.lineage_key = rollup.lineage_key
                    JOIN budget_subjects lineage_subject
                      ON lineage_subject.provider = member.provider
                     AND lineage_subject.subject_type = member.subject_type
                     AND lineage_subject.subject_id = member.subject_id
                    WHERE rollup.usage_day >= :since AND rollup.usage_day < :before
                      AND rollup.rollup_schema = 'total'
                      {entitlement_sql}
                    GROUP BY member.provider, member.subject_type, member.subject_id,
                             lineage_subject.subject_key
                    ORDER BY member.provider, member.subject_type, member.subject_id
                    """
                ),
                {"since": since, "before": before, **entitlement_params},
            )
        )
        .mappings()
        .all()
    )
    return tuple(
        BudgetLineageRollup(
            provider=str(row["provider"]),
            subject_type=str(row["subject_type"]),
            subject_id=str(row["subject_id"]),
            direct_cost_usd=exact_usd(row["direct_cost_usd"] or 0),
            descendant_cost_usd=exact_usd(row["descendant_cost_usd"] or 0),
            direct_requests=int(row["direct_requests"] or 0),
            descendant_requests=int(row["descendant_requests"] or 0),
        )
        for row in rows
    )


__all__ = [
    "BudgetCounterStatus",
    "BudgetLineageRollup",
    "BudgetRollupRow",
    "REGISTERED_ROLLUP_SCHEMAS",
    "load_budget_counter_status_in_session",
    "load_budget_lineage_rollups_in_session",
    "load_budget_rollups_in_session",
]
