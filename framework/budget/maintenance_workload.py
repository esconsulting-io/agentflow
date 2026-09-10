"""Bound sleep-time maintenance spend per tenant per calendar month.

Sleep-time maintenance — the memory maintainer and the Wiki curator that review
a conversation after it settles — is recurring background spend the tenant never
asked for turn by turn. ES-289 showed it can amplify without anyone noticing.
``framework.observability.usage_context`` makes that spend *visible* by giving
it its own reserved attribution name; this module makes it *bounded*.

Where this sits
---------------

The provider-extensible per-attempt escrow path is retired, so this is a
dedicated pre-dispatch admission check at the maintenance entry point. It does
not add a half-supported counter kind to the public administrator policy API.

Why it cannot fail user-facing chat
-----------------------------------

Only maintenance calls this gate. Interactive chat never reads this cap or
raises :class:`MaintenanceWorkloadBudgetExhausted`. Exhaustion pauses
maintenance and nothing else. That separation is the point: capping any
dimension chat and maintenance share — tenant, model, provider, operation, even
agent — would throttle the user's turn to contain a background leak.

Exactness
---------

The cap basis is *recorded* ledger spend for the reserved attribution name.
Spend already dispatched but not yet settled is not counted, so a period can
overshoot its cap by at most the maintenance work in flight when the last
admission passed. Maintenance is claimed one operation at a time per
conversation (``conversation_maintenance_progress``), so that overshoot is
bounded by concurrent maintenance workers, not by conversation volume. This is
an admission gate, not a ledger; provider-attempt accounting still owns
settlement.

The gate fails closed. An unreadable cap or spend basis pauses maintenance
rather than admitting unmeasured spend — safe precisely because a paused
maintainer costs a tenant nothing but a deferred memory.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from decimal import Decimal

from framework.budget.policy import exact_usd
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment
from framework.observability.usage_context import MAINTENANCE_USAGE_AGENT_NAME

logger = get_logger()

# The ``workload`` dimension value for sleep-time conversation maintenance.
# Stable identity: it keys the budget counter, so renaming it silently resets a
# tenant's period. Distinct from the display attribution name on purpose — one
# is a bar label, the other a policy selector.
MAINTENANCE_WORKLOAD = "sleep_time_maintenance"


class MaintenanceWorkloadNotAdmitted(RuntimeError):
    """Sleep-time maintenance must not dispatch a provider call right now.

    Raised only on the maintenance path. Callers treat it as a pause: release
    the claim without consuming it, so the pending work is retried in a period
    that has allowance rather than being recorded as complete. ``maintenance_outcome``
    is the stable outcome name the caller reports; the two reasons are kept
    apart because "over the configured cap" and "cannot tell" call for different
    operator responses.
    """

    maintenance_outcome = "budget_not_admitted"

    def __init__(self, message: str, *, tenant_id: str) -> None:
        super().__init__(message)
        self.tenant_id = tenant_id


class MaintenanceWorkloadBudgetExhausted(MaintenanceWorkloadNotAdmitted):
    """The tenant's maintenance budget for this month admits no further work."""

    maintenance_outcome = "budget_exhausted"

    def __init__(self, *, tenant_id: str, recorded_spend_usd: Decimal, monthly_cap_usd: Decimal) -> None:
        super().__init__(
            f"Maintenance budget exhausted for tenant {tenant_id}: "
            f"{recorded_spend_usd} of {monthly_cap_usd} USD recorded this month",
            tenant_id=tenant_id,
        )
        self.recorded_spend_usd = recorded_spend_usd
        self.monthly_cap_usd = monthly_cap_usd


class MaintenanceWorkloadBudgetUnavailable(MaintenanceWorkloadNotAdmitted):
    """The cap or its spend basis could not be read, so no spend is admitted."""

    maintenance_outcome = "budget_unavailable"

    def __init__(self, *, tenant_id: str) -> None:
        super().__init__(
            f"Maintenance budget basis is unavailable for tenant {tenant_id}",
            tenant_id=tenant_id,
        )


def _month_start(instant: datetime) -> datetime:
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("Maintenance budget instant must be timezone-aware")
    utc = instant.astimezone(timezone.utc)
    return datetime(utc.year, utc.month, 1, tzinfo=timezone.utc)


async def _read_in_tenant_scope(tenant_id: str, read: Callable[[], Awaitable[Decimal]]) -> Decimal:
    """Run ``read`` with the tenant ContextVar pinned to ``tenant_id``.

    Both figures this gate compares resolve their cache key and their database
    connection from the ambient tenant. Sleep-time runs off-request, where the
    tool-context tenant and the database-connection tenant are set by different
    callers and can diverge, so each read is scoped explicitly to the tenant
    being enforced rather than to whichever tenant the caller happens to be in:
    comparing one tenant's cap against another's spend would enforce the wrong
    budget, in both directions.

    ``framework.database.connection`` is imported inside the function, as
    elsewhere in this module, to keep the import cycle closed.
    """
    from framework.database.connection import get_current_tenant, tenant_context

    if get_current_tenant() == tenant_id:
        return await read()
    async with tenant_context(tenant_id):
        return await read()


async def recorded_maintenance_month_spend(tenant_id: str, *, now: datetime | None = None) -> Decimal:
    """Return the tenant's recorded maintenance spend for the current month.

    Scoped explicitly to ``tenant_id``'s database, for the reason given on
    :func:`_read_in_tenant_scope`: reading the wrong tenant's ledger here would
    enforce one tenant's cap against another's spend.
    """
    from framework.billing.monthly_spend import recorded_workload_month_spend
    from framework.database.connection import get_database

    async def _read() -> Decimal:
        db = await get_database()
        async with db.async_session_factory() as session:
            return await recorded_workload_month_spend(
                session,
                tenant_name=tenant_id,
                month_start=_month_start(now or datetime.now(timezone.utc)),
                attribution_name=MAINTENANCE_USAGE_AGENT_NAME,
            )

    return await _read_in_tenant_scope(tenant_id, _read)


async def admit_maintenance_workload_spend(tenant_id: str, *, now: datetime | None = None) -> None:
    """Admit one maintenance operation, or raise to pause the workload.

    Two reads per admitted operation: the short-TTL-cached tenant cap and one
    aggregate over this tenant's maintenance ledger rows for the month. Neither
    grows with conversation count or usage history.
    """
    from framework.services.tenant_config_service import get_maintenance_monthly_cap

    try:
        # Validate the configured cap through the policy contract so a
        # malformed or negative cap is rejected here rather than silently
        # enforced as some coerced value. The cap read is scoped like the spend
        # read: the cache key and the ``tenant_config`` row behind it follow the
        # ambient tenant, so both sides of one comparison come from the database
        # of the tenant being enforced.
        cap_usd = await _read_in_tenant_scope(tenant_id, get_maintenance_monthly_cap)
        monthly_cap_usd = exact_usd(cap_usd)
        recorded_spend_usd = await recorded_maintenance_month_spend(tenant_id, now=now)
    except Exception as error:  # noqa: BLE001 - any unreadable basis must pause, not spend
        logger.warning(
            f"Maintenance budget basis unavailable for tenant {tenant_id}; pausing maintenance: {error}",
            event="maintenance_budget.basis_unavailable",
            data={"tenant": tenant_id, "error": str(error)},
        )
        raise MaintenanceWorkloadBudgetUnavailable(tenant_id=tenant_id) from error

    if recorded_spend_usd < monthly_cap_usd:
        return

    logger.warning(
        f"Sleep-time maintenance paused for tenant {tenant_id}: "
        f"{recorded_spend_usd} USD recorded against a {monthly_cap_usd} USD monthly cap",
        event="maintenance_budget.exhausted",
        data={
            "tenant": tenant_id,
            "workload": MAINTENANCE_WORKLOAD,
            "recorded_spend_usd": str(recorded_spend_usd),
            "monthly_cap_usd": str(monthly_cap_usd),
        },
    )
    safe_increment("maintenance_budget.exhausted", tags=[f"tenant:{tenant_id}"])
    raise MaintenanceWorkloadBudgetExhausted(
        tenant_id=tenant_id,
        recorded_spend_usd=recorded_spend_usd,
        monthly_cap_usd=monthly_cap_usd,
    )


__all__ = [
    "MAINTENANCE_WORKLOAD",
    "MaintenanceWorkloadBudgetExhausted",
    "MaintenanceWorkloadBudgetUnavailable",
    "MaintenanceWorkloadNotAdmitted",
    "admit_maintenance_workload_spend",
    "recorded_maintenance_month_spend",
]
