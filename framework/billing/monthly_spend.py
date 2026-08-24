"""The single owner of "month-to-date LLM spend".

Two callers ask this question and must never disagree about the answer: the
pre-dispatch budget preflight, which compares it against a cap, and the admin
enforcement diagnostics, which explain that same comparison to a tenant admin.
They differ only in how much detail they need back, so they share one CTE and
project it differently.

Spend has two halves:

* **recorded** -- ``tenant_month_spend``, the counter ``0208`` maintains inside
  the same transaction as the ledger insert. One row per principal active in
  the month, so reading it does not grow with the tenant's usage history.
* **pending** -- outbox rows whose usage event has not landed in the ledger yet.
  That spend is real and already committed to a provider, so enforcement counts
  it, but the counter has not seen it. The anti-join against
  ``llm_usage_events`` is what stops a row being counted in both halves as it
  crosses over.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.services.outbox_handlers import HANDLER_RECORD_LLM_USAGE

# ``user_id`` is COALESCE'd to '' on both halves so an unattributed ledger row
# and an unattributed outbox row land in the same bucket -- the counter already
# stores '' for them, and grouping them apart would report one principal twice.
# ``principal_type`` needs no such treatment on the recorded half:
# ``llm_usage_events.principal_type`` is NOT NULL. The outbox mirror column is
# nullable, so only that half defaults.
_MONTH_SPEND_CTE = """
    WITH recorded AS (
        SELECT
            user_id,
            principal_type,
            total_cost_usd AS recorded_cost_usd,
            0::NUMERIC AS pending_cost_usd
        FROM tenant_month_spend
        WHERE tenant_name = :tenant
          AND month = :month_start
    ),
    pending AS (
        SELECT
            COALESCE(candidate.usage_user_id, '') AS user_id,
            COALESCE(candidate.usage_principal_type, 'system') AS principal_type,
            0::NUMERIC AS recorded_cost_usd,
            candidate.usage_total_cost_usd AS pending_cost_usd
        FROM (
            SELECT DISTINCT ON (outbox.usage_event_key)
                outbox.usage_event_key,
                outbox.usage_user_id,
                outbox.usage_principal_type,
                outbox.usage_total_cost_usd
            FROM persistence_outbox outbox
            WHERE outbox.handler = :usage_handler
              AND outbox.usage_created_at >= :month_since
              AND outbox.usage_tenant_name = :tenant
              AND outbox.usage_event_key IS NOT NULL
            ORDER BY outbox.usage_event_key, outbox.created_at, outbox.id
        ) candidate
        WHERE NOT EXISTS (
            SELECT 1
            FROM llm_usage_events landed
            WHERE landed.tenant_name = :tenant
              AND landed.usage_event_key = candidate.usage_event_key
        )
    ),
    month_spend AS (
        SELECT * FROM recorded
        UNION ALL
        SELECT * FROM pending
    )
"""

_TENANT_AND_USER_TOTALS_SQL = sa.text(
    _MONTH_SPEND_CTE
    + """
    SELECT
        COALESCE(SUM(recorded_cost_usd + pending_cost_usd), 0) AS tenant_spend_usd,
        COALESCE(SUM(recorded_cost_usd + pending_cost_usd) FILTER (WHERE user_id = :user_id), 0) AS user_spend_usd
    FROM month_spend
    """
)

_BY_PRINCIPAL_SQL = sa.text(
    _MONTH_SPEND_CTE
    + """
    SELECT
        user_id,
        principal_type,
        COALESCE(SUM(recorded_cost_usd), 0) AS recorded_cost_usd,
        COALESCE(SUM(pending_cost_usd), 0) AS pending_cost_usd
    FROM month_spend
    GROUP BY user_id, principal_type
    ORDER BY COALESCE(SUM(recorded_cost_usd), 0) + COALESCE(SUM(pending_cost_usd), 0) DESC,
             user_id
    """
)


@dataclass(frozen=True, slots=True)
class MonthSpendByPrincipal:
    """One month's spend for one principal, split by whether it has landed.

    ``user_id`` is ``''`` for ledger rows with no attributed principal.

    Costs stay ``Decimal``: the ledger and the counter are both unconstrained
    NUMERIC, so narrowing to ``float`` here would round exactly the spend the
    exact-cost pipeline exists to preserve.
    """

    user_id: str
    principal_type: str
    recorded_cost_usd: Decimal
    pending_cost_usd: Decimal


def _bind_parameters(tenant_name: str, month_start: datetime) -> dict[str, object]:
    """Bind the month window both halves are read through.

    ``month_start`` is the UTC first-of-month instant. The counter is keyed by
    that date and the outbox is filtered by that instant; deriving both from one
    argument is what keeps the two halves on the same boundary.
    """
    return {
        "tenant": tenant_name,
        "month_start": month_start.date(),
        "month_since": month_start,
        "usage_handler": HANDLER_RECORD_LLM_USAGE,
    }


async def recorded_and_pending_month_spend(
    session: AsyncSession,
    *,
    tenant_name: str,
    month_start: datetime,
    user_id: str | None,
) -> tuple[Decimal, Decimal]:
    """Return ``(tenant_spend_usd, user_spend_usd)`` for the month.

    Aggregated in PostgreSQL rather than in Python: this runs in front of every
    LLM call, so it returns one row regardless of how many principals the tenant
    has active. A ``user_id`` of ``None`` yields zero for the user half,
    which is the same answer the caller wants when there is no principal to
    reserve against.
    """
    row = (
        await session.execute(
            _TENANT_AND_USER_TOTALS_SQL,
            {**_bind_parameters(tenant_name, month_start), "user_id": user_id},
        )
    ).one()
    return Decimal(str(row.tenant_spend_usd or 0)), Decimal(str(row.user_spend_usd or 0))


async def month_spend_by_principal(
    session: AsyncSession,
    *,
    tenant_name: str,
    month_start: datetime,
) -> list[MonthSpendByPrincipal]:
    """Return the same month's spend broken down per principal, recorded and pending apart.

    Unbounded by design: the only caller is an admin diagnostics endpoint that
    renders the full roster.
    """
    rows = (await session.execute(_BY_PRINCIPAL_SQL, _bind_parameters(tenant_name, month_start))).mappings().all()
    return [
        MonthSpendByPrincipal(
            user_id=row["user_id"],
            principal_type=row["principal_type"],
            recorded_cost_usd=Decimal(str(row["recorded_cost_usd"] or 0)),
            pending_cost_usd=Decimal(str(row["pending_cost_usd"] or 0)),
        )
        for row in rows
    ]


__all__ = [
    "MonthSpendByPrincipal",
    "month_spend_by_principal",
    "recorded_and_pending_month_spend",
]
