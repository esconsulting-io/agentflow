"""Exact immutable opening charges; live attempts use the delivery ledger."""

from datetime import date
from decimal import Decimal
from typing import Any

import sqlalchemy as sa

from agentflow_core.budget.policy import exact_usd


async def opening_settled_in_session(
    session: Any, *, tenant: str, subject: str, period: date, include_unscoped: bool
) -> Decimal:
    """Read under the authority lock, or enrollment's financial insertion fence."""
    settled = await session.scalar(
        sa.text("""
        SELECT coalesce(sum(u.total_cost_usd+coalesce(c.adjustment,0)),0)
        FROM budget_opening_usage o JOIN llm_usage_events u ON u.id=o.usage_event_id
        LEFT JOIN LATERAL (SELECT sum(amount_usd) AS adjustment FROM llm_usage_adjustments
            WHERE usage_event_id=u.id) c ON true
        WHERE u.tenant_name=:tenant
            AND (u.budget_subject_key=:subject OR (:unscoped AND u.budget_subject_key IS NULL))
            AND coalesce(u.budget_period_start,date_trunc('month',u.created_at AT TIME ZONE 'UTC')::date)=:period
        """),
        {"tenant": tenant, "subject": subject, "period": period, "unscoped": include_unscoped},
    )
    return exact_usd(Decimal(settled))
