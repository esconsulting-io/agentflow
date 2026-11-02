"""Dedicated bounded scheduled lane; never claims reporting or generic outbox."""

import asyncio
from collections.abc import Callable, Collection
from contextvars import ContextVar
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any

from framework.budget.funder_authority import AuthorityUnavailable, FunderRedisAuthority
from framework.budget.funder_delivery import deliver_funder_events, expire_unknown_holds, recover_funder_reservations
from framework.budget.funder_enrollment import reconcile_missing_tenant_budget, resolve_tenant_budget_context
from framework.budget.funder_enrollment_requests import reconcile_requested_funders
from framework.budget.funder_policy_changes import deliver_due_policy_changes
from framework.budget.funder_reconciliation import reconcile_due_funders
from framework.budget.funder_rollover import roll_over_due_funders
from framework.budget.initialization_status import inspect_budget_initialization
from framework.budget.policy_initialization import BudgetPolicyInitializationConflict
from framework.budget.unknown_holds import settle_unknown_from_openrouter
from framework.database.connection import get_async_session
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment
from framework.security.redaction import redact_text
from framework.workers.scheduled_job_worker import poll_tenant, register_job_handler

logger = get_logger()
TENANT_CONCURRENCY = 2
_authority: ContextVar[FunderRedisAuthority] = ContextVar("funder_recovery_authority")


async def _recover(tenant_id: str, _config: dict[str, Any]) -> dict[str, Any]:
    from config import settings as config

    count = await recover_funder_reservations(get_async_session, tenant_id=tenant_id)
    from framework.batch.provider_batches import PROVIDER_BATCH_COMPLETION_WINDOW_HOURS

    expired = await expire_unknown_holds(
        get_async_session,
        tenant_id=tenant_id,
        hold_seconds=config.AGENTFLOW_BUDGET_UNKNOWN_HOLD_HOURS * 3600,
        provider_batch_hold_seconds=(
            PROVIDER_BATCH_COMPLETION_WINDOW_HOURS + config.AGENTFLOW_PROVIDER_BATCH_HOLD_MARGIN_HOURS
        )
        * 3600,
    )
    resolved = await settle_unknown_from_openrouter(get_async_session, _authority.get().redis, tenant_id=tenant_id)
    policies = await deliver_due_policy_changes(get_async_session, _authority.get())
    return {
        "unknown_retained": count,
        "unknown_settled_from_provider": resolved,
        "unknown_holds_expired": expired,
        "policy_changes": policies,
    }


async def _deliver(tenant_id: str, _config: dict[str, Any]) -> dict[str, Any]:
    await _users(tenant_id, only_missing=True)
    await _runs(tenant_id, only_missing=True)
    count = await deliver_funder_events(get_async_session, _authority.get(), tenant_id=tenant_id)
    return {"delivered": count}


async def _users(tenant_id: str, *, only_missing: bool = False) -> bool:
    from datetime import datetime, timezone

    import sqlalchemy as sa

    from config import settings as config
    from framework.budget.funder_delivery import bounded_session
    from framework.budget.identity import TenantShardIdentity
    from framework.budget.user_reconciliation import reconcile_users
    from framework.budget.user_redis import UserCounter, UserRedisCounter

    shard = TenantShardIdentity.from_tenant_database(
        environment=config.settings.ENVIRONMENT,
        tenant_database=tenant_id,
    )
    period = datetime.now(timezone.utc).date().replace(day=1)
    try:
        async with bounded_session(get_async_session) as session:
            pending_periods = (
                (
                    await session.execute(
                        sa.text("""
                SELECT DISTINCT b.period_start FROM funder_delivery_events e
                JOIN funder_attempt_bindings b USING(attempt_id)
                JOIN funder_authorities a USING(subject_key,period_start)
                WHERE a.tenant_name=:tenant AND a.status='active'
                    AND e.delivered_generation IS NULL AND e.sequence>a.replay_cutoff
                ORDER BY b.period_start DESC LIMIT 12
            """),
                        {"tenant": tenant_id},
                    )
                )
                .scalars()
                .all()
            )
        recovered = True
        for target in sorted(set(pending_periods) | {period}):
            counter = UserCounter(shard, target, "baseline")
            if only_missing:
                try:
                    await UserRedisCounter(_authority.get().redis).read(counter)
                    if not await _authority.get().redis.hget(counter.prefix + ":recovery", "requested"):
                        continue
                except AuthorityUnavailable:
                    pass
            recovered = (
                await reconcile_users(
                    get_async_session,
                    _authority.get(),
                    tenant_id=tenant_id,
                    shard=shard,
                    period_start=target,
                )
                and recovered
            )
        return recovered
    except Exception:
        logger.error(
            "User Redis recovery unavailable; funder recovery continues",
            event="user_budget_redis_reconciliation_unavailable",
            data={"tenant_id": tenant_id},
            exc_info=True,
        )
        return False


async def _runs(tenant_id: str, *, only_missing: bool = False) -> bool:
    from config import settings as config
    from framework.budget.identity import TenantShardIdentity
    from framework.budget.run_budget import RunCounter, RunRedisCounter
    from framework.budget.user_reconciliation import reconcile_runs

    shard = TenantShardIdentity.from_tenant_database(
        environment=config.settings.ENVIRONMENT,
        tenant_database=tenant_id,
    )
    counter = RunCounter(shard, "baseline")
    try:
        if only_missing:
            try:
                await RunRedisCounter(_authority.get().redis).read(counter)
                if not await _authority.get().redis.hget(counter.prefix + ":recovery", "requested"):
                    return True
            except AuthorityUnavailable:
                pass
        return await reconcile_runs(get_async_session, _authority.get(), tenant_id=tenant_id, shard=shard)
    except Exception:
        logger.error(
            "Run Redis recovery unavailable; funder recovery continues",
            event="run_budget_redis_reconciliation_unavailable",
            data={"tenant_id": tenant_id},
            exc_info=True,
        )
        return False


async def _reconcile(_tenant_id: str, _config: dict[str, Any]) -> dict[str, Any]:
    users = await _users(_tenant_id)
    runs = await _runs(_tenant_id)
    try:
        async with asyncio.timeout(10):
            enrollment = await reconcile_missing_tenant_budget(get_async_session, _authority.get())
    except (AuthorityUnavailable, BudgetPolicyInitializationConflict, PermissionError) as exc:
        logger.warning(
            "Initial budget reconciliation blocked",
            event="budget_initialization_blocked",
            data={"tenant": _tenant_id, "error": redact_text(str(exc))},
        )
        enrollment = "unavailable"
    except Exception as exc:  # noqa: BLE001 - isolate enrollment from independent financial recovery
        # Unresolved legacy accounting or unavailable configuration must not
        # prevent recovery of already-enrolled HQ/location budgets.
        logger.error(
            "Initial budget reconciliation unavailable",
            event="budget_initialization_failed",
            data={"tenant": _tenant_id, "error_type": type(exc).__name__, "error": redact_text(str(exc))},
        )
        enrollment = "unavailable"
    safe_increment("budget.enrollment", tags=[f"tenant:{_tenant_id}", f"outcome:{enrollment}"])
    # Existing authorities receive recovery before new scoped enrollment, so a
    # slow scope resolver cannot consume the tenant poll budget ahead of them.
    rollover = await roll_over_due_funders(get_async_session, _authority.get())
    reconciliation = await reconcile_due_funders(get_async_session, _authority.get())
    try:
        scoped_enrollment = await reconcile_requested_funders(get_async_session, _authority.get())
    except Exception as exc:  # noqa: BLE001 - preserve independent recovery on infrastructure failure
        logger.error(
            "Scoped budget enrollment unavailable",
            event="budget.scoped_enrollment.failed",
            data={"tenant": _tenant_id, "error": redact_text(str(exc))},
        )
        scoped_enrollment = {"unavailable": 1}
    try:
        from config import settings as config

        async with asyncio.timeout(10):
            context = await resolve_tenant_budget_context()
            status = await inspect_budget_initialization(
                get_async_session,
                context=context,
                environment=config.settings.ENVIRONMENT,
                period_start=datetime.now(timezone.utc).date().replace(day=1),
                live_reader=_authority.get().read,
            )
        initialization = {**asdict(status), "period_start": status.period_start.isoformat(), "ready": status.ready}
        logger.info("Budget initialization inspected", event="budget_initialization_outcome", data=initialization)
    except Exception as exc:  # noqa: BLE001 - diagnostics must not undo completed recovery
        initialization = {"ready": False, "reason": "inspection_unavailable"}
        logger.error(
            "Budget initialization inspection unavailable",
            event="budget_initialization_inspection_failed",
            data={"tenant": _tenant_id, "error_type": type(exc).__name__, "error": redact_text(str(exc))},
        )
    return {
        "enrollment": enrollment,
        "scoped_enrollment": scoped_enrollment,
        "initialization": initialization,
        "users": users,
        "runs": runs,
        "rollover": rollover,
        "reconciliation": reconciliation,
    }


def register_funder_handlers() -> None:
    """Stable registrations; pool ownership remains in the worker task context."""
    register_job_handler("funder_reservation_recovery", _recover)
    register_job_handler("funder_settlement_delivery", _deliver)
    register_job_handler("funder_hourly_reconciliation", _reconcile)


async def run_funder_recovery_worker(redis_url: str, tenant_names: Callable[[], Collection[str]]) -> None:
    """Reconcile missing primary funding and existing authorities without provider calls.

    Saved primary budgets are enrolled with their historical charges. Existing
    funders receive hourly evidence reconciliation and
    bounded generation recovery. Reporting and the generic outbox stay out
    of this lane, including during a recovery retry.
    Enabled compositions also advance previously cut-over funders into the
    current month, revalidating their current policy and scope-owned cap.

    At most two tenant polls and two DB sessions run concurrently. Each delivery
    batch has a twenty-second I/O budget. Existing scheduled execution leases and
    per-event claims allow multiple worker replicas without duplicate effects.
    """
    while True:
        try:
            async with FunderRedisAuthority.connect(redis_url, max_connections=TENANT_CONCURRENCY) as authority:
                register_funder_handlers()
                _authority.set(authority)
                while True:
                    # Chunk tasks, not merely a semaphore over every known tenant.
                    names = sorted(tenant_names())
                    for start in range(0, len(names), TENANT_CONCURRENCY):

                        async def poll(name: str) -> None:
                            try:
                                await asyncio.wait_for(poll_tenant(name, funder_recovery=True), timeout=50)
                            except Exception:
                                logger.error("Funder recovery tenant poll failed", data={"tenant": name}, exc_info=True)

                        await asyncio.gather(*(poll(name) for name in names[start : start + TENANT_CONCURRENCY]))
                    await asyncio.sleep(10)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("Funder recovery Redis authority unavailable; no fallback", exc_info=True)
            await asyncio.sleep(30)
