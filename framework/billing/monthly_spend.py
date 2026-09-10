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

# The workload half of the same question. It cannot reuse either half above:
# ``tenant_month_spend`` counts a month per principal with no workload
# dimension, and the outbox mirror carries no attribution name, so a workload's
# pending spend is not attributable there. It therefore reads the ledger
# directly, filtered on the reserved platform attribution name the workload
# stamps on its rows. Bounded by ``llm_usage_events_named_workload_month_idx``
# (tenant_name, agent_name, created_at) WHERE agent_name IS NOT NULL AND
# agent_id IS NULL, so the scan is this tenant's platform-attributed rows for
# this workload this month, not the tenant's usage history.
#
# ``agent_id IS NULL`` is what makes the name an exact platform identity rather
# than a display string. A platform-attributed row never carries an agent id:
# ``maintenance_usage_attribution`` clears the ``agent_id`` contextvar before
# stamping the name, and ``_resolve_usage_agent_id`` returns ``None`` for any
# row whose attribution came from a name. A real agent's rows always carry the
# id the agent ran under. The agent catalog refuses the reserved names on
# create and rename, but it cannot refuse a row that predates the reservation:
# ``Maintenance`` is an entirely plausible name for a customer's own agent, and
# without this predicate that tenant's ordinary chat spend would be summed into
# the cap basis and pause background maintenance early. Narrowing the index by
# the same predicate keeps the scan bounded in exactly that case, where the
# collided agent may own a whole month of chat rows under this name.
#
# Counts ``llm_usage_adjustments`` because every other reader of this ledger
# does. ``tenant_month_spend`` -- the basis the tenant/user caps enforce against
# -- is moved by the ``llm_usage_adjustments_month_spend`` trigger ``0215``
# installs, which adds each adjustment's ``amount_usd`` into the counter, and
# ``USAGE_ROWS_CTE`` adds an event's linked adjustments into the
# ``total_cost_usd`` the usage page reports. Summing the charge alone here would
# be the one basis that ignores a correction, so the workload cap, the
# tenant/user caps and the figure a tenant is shown would disagree about the
# same rows.
#
# The lateral is driven by the event ids the index scan already matched and hits
# ``llm_usage_adjustments_event_created_idx`` (usage_event_id, created_at, id),
# so adjustments are never scanned independently of this month's workload rows.
# Its aggregate always yields exactly one row, so the join neither drops nor
# duplicates an event.
_WORKLOAD_MONTH_SPEND_SQL = sa.text(
    """
    SELECT COALESCE(SUM(event.total_cost_usd + adjustments.total_cost_usd), 0) AS workload_spend_usd
    FROM llm_usage_events event
    LEFT JOIN LATERAL (
        SELECT COALESCE(SUM(adjustment.amount_usd), 0) AS total_cost_usd
        FROM llm_usage_adjustments adjustment
        WHERE adjustment.usage_event_id = event.id
    ) adjustments ON TRUE
    WHERE event.tenant_name = :tenant
      AND event.agent_name = :attribution_name
      AND event.agent_id IS NULL
      AND event.created_at >= :month_since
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


async def recorded_workload_month_spend(
    session: AsyncSession,
    *,
    tenant_name: str,
    month_start: datetime,
    attribution_name: str,
) -> Decimal:
    """Return one workload's recorded month-to-date spend for ``tenant_name``.

    ``attribution_name`` is a reserved platform attribution name (see
    ``framework.observability.usage_context``). The agent catalog refuses those
    names on create and rename, but a tenant that already held an agent under
    one keeps it, so the name alone is a display string a tenant can collide
    with. The ``agent_id IS NULL`` predicate is what makes this an exact
    identity: platform attribution clears the agent id before stamping the
    name, so a collided agent's own usage rows -- which always carry its id --
    are excluded from this basis even though they share the name.

    One aggregate statement returning one row, independent of how many events
    the workload produced. "Recorded" is exact: spend already dispatched but not
    yet landed in the ledger is not counted here, so a caller enforcing a cap
    admits at most its own in-flight work beyond the cap. Landed spend is the
    effective cost -- each event's charge plus its linked adjustments -- the same
    ledger the tenant/user cap counter and the usage page report.
    """
    spend = await session.scalar(
        _WORKLOAD_MONTH_SPEND_SQL,
        {
            "tenant": tenant_name,
            "attribution_name": attribution_name,
            "month_since": month_start,
        },
    )
    return Decimal(str(spend or 0))


__all__ = [
    "MonthSpendByPrincipal",
    "month_spend_by_principal",
    "recorded_and_pending_month_spend",
    "recorded_workload_month_spend",
]
