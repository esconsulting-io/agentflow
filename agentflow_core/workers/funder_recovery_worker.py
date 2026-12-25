"""Funder recovery lane: the scheduled funder jobs on their own bounded loop, apart from reporting and the outbox."""

import asyncio
from collections.abc import Callable, Collection
from contextvars import ContextVar
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, NoReturn

import sqlalchemy as sa

from agentflow_core.batch.provider_batches import PROVIDER_BATCH_COMPLETION_WINDOW_HOURS
from agentflow_core.budget.contributed_context import snapshot_budget_policy_defaults
from agentflow_core.budget.funder_authority import AuthorityUnavailable, FunderRedisAuthority
from agentflow_core.budget.funder_delivery import (
    SessionFactory,
    bounded_session,
    deliver_funder_events,
    expire_unknown_holds,
    recover_funder_reservations,
    require_tenant,
)
from agentflow_core.budget.funder_enrollment import reconcile_missing_funder, resolve_tenant_budget_context
from agentflow_core.budget.funder_enrollment_requests import reconcile_requested_funders
from agentflow_core.budget.funder_period_retirement import retire_closed_funder_receipts
from agentflow_core.budget.funder_policy_changes import deliver_due_policy_changes
from agentflow_core.budget.funder_reconciliation import reconcile_due_funders
from agentflow_core.budget.funder_retirement import retire_due_funder_generations
from agentflow_core.budget.funder_rollover import roll_over_due_funders
from agentflow_core.budget.identity import TenantShardIdentity
from agentflow_core.budget.initialization_status import inspect_budget_initialization
from agentflow_core.budget.policy_initialization import (
    BudgetPolicyInitializationConflict,
    initialize_budget_policies_in_session,
)
from agentflow_core.budget.run_budget import RunCounter, RunRedisCounter
from agentflow_core.budget.user_reconciliation import reconcile_runs, reconcile_users
from agentflow_core.budget.user_redis import UserCounter, UserRedisCounter
from agentflow_core.config.settings import settings as config_settings
from agentflow_core.database.connection import get_async_session, get_current_tenant
from agentflow_core.extensions.loader import load_configured_extensions
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment
from agentflow_core.security.redaction import redact_text
from agentflow_core.workers.outbox_worker import IDLE_POLL_SECONDS, run_financial_projection_worker
from agentflow_core.workers.scheduled_job_registry import register_job_handler
from agentflow_core.workers.scheduled_job_worker import ScheduledJobLane, poll_tenant
from agentflow_core.workers.supervision import PerTenantPoller, run_per_tenant_poller, supervise
from agentflow_core.workers.unknown_holds import settle_unknown_from_openrouter

logger = get_logger()
TENANT_CONCURRENCY = 2
TENANT_POLL_TIMEOUT_SECONDS = 50
POLL_INTERVAL_SECONDS = 10
AUTHORITY_RETRY_SECONDS = 30
INITIALIZATION_TIMEOUT_SECONDS = 10
_authority: ContextVar[FunderRedisAuthority] = ContextVar("funder_recovery_authority")


async def handle_funder_reservation_recovery(tenant_id: str, _config: dict[str, Any]) -> dict[str, Any]:
    """Retain or settle unknown reservations, expire stale holds, and deliver due policy changes."""
    count = await recover_funder_reservations(get_async_session, tenant_id=tenant_id)
    expired = await expire_unknown_holds(
        get_async_session,
        tenant_id=tenant_id,
        hold_seconds=config_settings.AGENTFLOW_BUDGET_UNKNOWN_HOLD_HOURS * 3600,
        provider_batch_hold_seconds=(
            PROVIDER_BATCH_COMPLETION_WINDOW_HOURS + config_settings.AGENTFLOW_PROVIDER_BATCH_HOLD_MARGIN_HOURS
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


async def handle_funder_settlement_delivery(tenant_id: str, _config: dict[str, Any]) -> dict[str, Any]:
    """Rebuild missing user and run counters, then deliver pending funder events."""
    await reconcile_user_counters(tenant_id, only_missing=True)
    await reconcile_run_counters(tenant_id, only_missing=True)
    count = await deliver_funder_events(get_async_session, _authority.get(), tenant_id=tenant_id)
    return {"delivered": count}


async def _recovery_requested(counter_reader: Callable[[], Any], recovery_key: str) -> bool:
    """Whether a counter needs rebuilding: Redis cannot serve it, or its recovery flag is set."""
    try:
        await counter_reader()
        return bool(await _authority.get().redis.hget(recovery_key, "requested"))
    except AuthorityUnavailable:
        return True


async def reconcile_user_counters(tenant_id: str, *, only_missing: bool = False) -> bool:
    """Rebuild the tenant's per-user Redis counters for the current and pending-delivery periods.

    Returns whether every period reconciled. With ``only_missing``, a period whose counter exists and is not
    flagged for recovery is skipped. Failures are logged and reported as ``False`` so funder recovery continues.
    """
    shard = TenantShardIdentity.from_tenant_database(
        environment=config_settings.ENVIRONMENT,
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
                WHERE a.tenant_name=:tenant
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
            if only_missing and not await _recovery_requested(
                lambda counter=counter: UserRedisCounter(_authority.get().redis).read(counter),
                counter.prefix + ":recovery",
            ):
                continue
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
    except Exception:  # noqa: BLE001 - user counters must not block funder recovery.
        logger.error(
            "User Redis recovery unavailable; funder recovery continues",
            event="user_budget_redis_reconciliation_unavailable",
            data={"tenant_id": tenant_id},
            exc_info=True,
        )
        return False


async def reconcile_run_counters(tenant_id: str, *, only_missing: bool = False) -> bool:
    """Rebuild the tenant's run-budget Redis counter.

    With ``only_missing``, an existing counter that is not flagged for recovery is left alone. Failures are logged
    and reported as ``False`` so funder recovery continues.
    """
    shard = TenantShardIdentity.from_tenant_database(
        environment=config_settings.ENVIRONMENT,
        tenant_database=tenant_id,
    )
    counter = RunCounter(shard, "baseline")
    try:
        if only_missing and not await _recovery_requested(
            lambda: RunRedisCounter(_authority.get().redis).read(counter),
            counter.prefix + ":recovery",
        ):
            return True
        return await reconcile_runs(get_async_session, _authority.get(), tenant_id=tenant_id, shard=shard)
    except Exception:  # noqa: BLE001 - run counters must not block funder recovery.
        logger.error(
            "Run Redis recovery unavailable; funder recovery continues",
            event="run_budget_redis_reconciliation_unavailable",
            data={"tenant_id": tenant_id},
            exc_info=True,
        )
        return False


async def handle_funder_hourly_reconciliation(tenant_id: str, _config: dict[str, Any]) -> dict[str, Any]:
    """Reconcile counters, enroll missing budgets, roll over and reconcile funders, and report initialization.

    Each step is isolated: a failed generation retirement, enrollment or diagnostic is logged and reported without
    undoing the steps around it.
    """
    try:
        generations = await retire_due_funder_generations(get_async_session, _authority.get())
    except (AuthorityUnavailable, PermissionError) as exc:
        logger.warning(
            "Generation retirement unavailable; independent recovery continues",
            event="budget_generation_retirement_unavailable",
            data={"tenant": tenant_id, "error": redact_text(str(exc))},
        )
        generations = "unavailable"
    except Exception as exc:  # noqa: BLE001 - retirement must not block independent financial recovery
        logger.error(
            "Generation retirement failed; independent recovery continues",
            event="budget_generation_retirement_failed",
            data={"tenant": tenant_id, "error_type": type(exc).__name__, "error": redact_text(str(exc))},
            exc_info=True,
        )
        generations = "unavailable"
    if generations == "reclaiming":
        return {"generation_retirement": generations}
    users = await reconcile_user_counters(tenant_id)
    runs = await reconcile_run_counters(tenant_id)
    try:
        async with asyncio.timeout(INITIALIZATION_TIMEOUT_SECONDS):
            enrollment = await reconcile_missing_tenant_budget(get_async_session, _authority.get())
    except (AuthorityUnavailable, BudgetPolicyInitializationConflict, PermissionError) as exc:
        logger.warning(
            "Initial budget reconciliation blocked",
            event="budget_initialization_blocked",
            data={"tenant": tenant_id, "error": redact_text(str(exc))},
        )
        enrollment = "unavailable"
    except Exception as exc:  # noqa: BLE001 - isolate enrollment from independent financial recovery
        # Unresolved legacy accounting or unavailable configuration must not
        # prevent recovery of already-enrolled HQ/location budgets.
        logger.error(
            "Initial budget reconciliation unavailable",
            event="budget_initialization_failed",
            data={"tenant": tenant_id, "error_type": type(exc).__name__, "error": redact_text(str(exc))},
            exc_info=True,
        )
        enrollment = "unavailable"
    safe_increment("budget.enrollment", tags=[f"tenant:{tenant_id}", f"outcome:{enrollment}"])
    # Existing authorities receive recovery before new scoped enrollment, so a
    # slow scope resolver cannot consume the tenant poll budget ahead of them.
    rollover = await roll_over_due_funders(get_async_session, _authority.get())
    reconciliation = await reconcile_due_funders(get_async_session, _authority.get())
    retirement = await retire_closed_funder_receipts(get_async_session, _authority.get())
    try:
        scoped_enrollment = await reconcile_requested_funders(get_async_session, _authority.get())
    except Exception as exc:  # noqa: BLE001 - preserve independent recovery on infrastructure failure
        logger.error(
            "Scoped budget enrollment unavailable",
            event="budget.scoped_enrollment.failed",
            data={"tenant": tenant_id, "error": redact_text(str(exc))},
            exc_info=True,
        )
        scoped_enrollment = {"unavailable": 1}
    try:
        async with asyncio.timeout(INITIALIZATION_TIMEOUT_SECONDS):
            context = await resolve_tenant_budget_context()
            status = await inspect_budget_initialization(
                get_async_session,
                context=context,
                environment=config_settings.ENVIRONMENT,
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
            data={"tenant": tenant_id, "error_type": type(exc).__name__, "error": redact_text(str(exc))},
            exc_info=True,
        )
    return {
        "enrollment": enrollment,
        "scoped_enrollment": scoped_enrollment,
        "initialization": initialization,
        "users": users,
        "runs": runs,
        "rollover": rollover,
        "reconciliation": reconciliation,
        "receipt_retirement": retirement,
        "generation_retirement": generations,
    }


async def _deliver_tenant(name: str) -> int:
    await reconcile_user_counters(name, only_missing=True)
    await reconcile_run_counters(name, only_missing=True)
    return await deliver_funder_events(get_async_session, _authority.get(), tenant_id=name)


async def _delivery_loop(tenant_names: Callable[[], Collection[str]]) -> NoReturn:
    """Drain committed outcomes fairly without waiting for a cron occurrence.

    Each tenant retains the existing 100-event claim and its Redis time budget. Progress triggers another bounded
    pass, including ordered successors of partially filled batches; empty/error passes idle instead of busy-polling.
    """
    await run_per_tenant_poller(
        PerTenantPoller(
            name="workers.funder_settlement_delivery",
            poll=_deliver_tenant,
            interval_seconds=IDLE_POLL_SECONDS,
            tenant_timeout_seconds=TENANT_POLL_TIMEOUT_SECONDS,
            concurrency=TENANT_CONCURRENCY,
            drain_while_productive=True,
        ),
        tenant_names,
    )


async def _poll_recovery_jobs(name: str) -> None:
    await poll_tenant(name, lane=ScheduledJobLane.FUNDER_RECOVERY)


async def _scheduled_loop(tenant_names: Callable[[], Collection[str]]) -> NoReturn:
    await run_per_tenant_poller(
        PerTenantPoller(
            name="workers.funder_scheduled_recovery",
            poll=_poll_recovery_jobs,
            interval_seconds=POLL_INTERVAL_SECONDS,
            tenant_timeout_seconds=TENANT_POLL_TIMEOUT_SECONDS,
            concurrency=TENANT_CONCURRENCY,
            bind_tenant_context=False,
        ),
        tenant_names,
    )


def register_funder_handlers() -> None:
    """Register the funder job handlers; the Redis authority they use is bound per worker task."""
    register_job_handler("funder_reservation_recovery", handle_funder_reservation_recovery)
    register_job_handler("funder_hourly_reconciliation", handle_funder_hourly_reconciliation)


async def run_funder_recovery_worker(
    redis_url: str,
    tenant_names: Callable[[], Collection[str]],
    *,
    project_financial_outbox: bool = True,
) -> None:
    """Reconcile missing primary funding and existing authorities without provider calls.

    Saved primary budgets are enrolled with their historical charges. Existing
    funders receive hourly evidence reconciliation and
    bounded generation recovery. Financial receipt projection uses a fixed handler
    allowlist; reporting, provider jobs and arbitrary callbacks remain excluded.
    Enabled compositions also advance previously cut-over funders into the
    current month, revalidating their current policy and scope-owned cap.

    Independent settlement, projection and scheduled lanes each visit at most two tenants
    concurrently, with four Redis connections shared by the worker. Recovery
    cannot hold up committed settlements. Existing scheduled execution leases
    and per-event claims allow multiple worker replicas without duplicate effects.

    The full application worker starts its own projection lane alongside the general
    outbox worker. Standalone recovery owns financial projection independently of Redis.
    """

    async def redis_lanes() -> None:
        # No fallback authority: while Redis is unavailable the lanes stay down and the supervisor retries.
        await supervise(
            "workers.funder_redis_lanes",
            lambda: _run_funder_redis_lanes(redis_url, tenant_names),
            restart_base_seconds=AUTHORITY_RETRY_SECONDS,
            restart_max_seconds=AUTHORITY_RETRY_SECONDS,
        )

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(redis_lanes())
        if project_financial_outbox:
            tasks.create_task(run_financial_projection_worker(tenant_names), name="funder-financial-projection")


async def _run_funder_redis_lanes(redis_url: str, tenant_names: Callable[[], Collection[str]]) -> NoReturn:
    """One Redis authority session; the supervisor reconnects after ``AUTHORITY_RETRY_SECONDS`` when it fails."""
    async with FunderRedisAuthority.connect(redis_url, max_connections=2 * TENANT_CONCURRENCY) as authority:
        register_funder_handlers()
        token = _authority.set(authority)
        try:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(_delivery_loop(tenant_names), name="funder-settlement-delivery")
                tasks.create_task(_scheduled_loop(tenant_names), name="funder-scheduled-recovery")
        finally:
            _authority.reset(token)
    raise RuntimeError("funder Redis lanes stopped")


async def reconcile_missing_tenant_budget(sessions: SessionFactory, authority: FunderRedisAuthority) -> str:
    """Persist absent defaults, then enroll through existing evidence fences.

    Existing policies and financial state remain authoritative. No provider call,
    cap reset or outbox replay is performed here. One rebuild page bounds the
    first run; subsequent due-funder recovery resumes interrupted enrollment.
    """
    require_tenant(get_current_tenant())
    load_configured_extensions()
    async with bounded_session(sessions) as session:
        await initialize_budget_policies_in_session(session, snapshot_budget_policy_defaults())
        await session.commit()
    context = await resolve_tenant_budget_context()
    return await reconcile_missing_funder(sessions, authority, context=context)
