"""Tenant-local balance reads and rollup row shapes for budget status and reporting."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

import sqlalchemy as sa

from framework.budget.context import BudgetContext
from framework.budget.identity import canonical_budget_subject_key
from framework.budget.policy import exact_usd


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
            committed_cost_usd=Decimal(row["committed_cost_usd"]),
            unsettled_reserved_usd=exact_usd(row["unsettled_reserved_usd"]),
            outstanding_granted_usd=exact_usd(row["outstanding_granted_usd"]),
            retained_recovery_usd=exact_usd(row["retained_recovery_usd"]),
            request_count=int(row["request_count"]),
            over_limit=bool(row["over_limit"]),
        )
        for row in rows
    )


__all__ = [
    "BudgetCounterStatus",
    "BudgetLineageRollup",
    "BudgetRollupRow",
    "load_budget_counter_status_in_session",
]
