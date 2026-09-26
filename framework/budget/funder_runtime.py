"""Process-owned admission pool and read-only resolution of enrolled authority."""

import asyncio
from datetime import datetime
import time
from typing import Any
import uuid

import sqlalchemy as sa

from config import settings as config
from framework.budget.context import BudgetContext
from framework.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderRedisAuthority
from framework.budget.funder_delivery import (
    SessionFactory,
    bounded_session,
    deliver_funder_events,
    fence_from_row,
    require_tenant,
)
from framework.budget.identity import BudgetPeriod, TenantShardIdentity, canonical_budget_subject_key
from framework.database.connection import get_current_tenant
from framework.logging.enhanced_logger import get_logger

_authority: FunderRedisAuthority | None = None
_pool_owner: Any = None
_reconnect_lock = asyncio.Lock()
_reconnect_after = 0.0


async def recover_runtime_authority() -> FunderRedisAuthority:
    """Bound reconnect attempts after a non-enforcing startup failure.

    Requests do not queue behind a slow connection attempt. The next request
    after cooldown retries; normal initialized calls do no network I/O here.
    """
    global _reconnect_after
    if _authority is not None:
        return _authority
    if _reconnect_lock.locked() or time.monotonic() < _reconnect_after:
        return runtime_authority()
    async with _reconnect_lock:
        _reconnect_after = time.monotonic() + 30
        await start_funder_runtime()
    return runtime_authority()


class AuthorityNotEnrolled(AuthorityUnavailable):
    """No durable authority exists for this subject and current period; dispatch stays blocked."""


class AuthorityInitializing(AuthorityUnavailable):
    """A first-use owner may still be publishing this pool's initial balance."""


def runtime_authority() -> FunderRedisAuthority:
    if _authority is None:
        raise AuthorityUnavailable("Redis admission pool is not ready; provider dispatch is disabled")
    return _authority


async def deliver_committed_outcome(sessions: SessionFactory, *, tenant_id: str, attempt_id: uuid.UUID) -> None:
    """Replace this attempt's hold with its just-committed outcome before the call returns.

    The committed delivery event stays the source of truth: this only claims it
    early through the same idempotent claim/ack protocol the scheduled lane
    uses. Any failure leaves the event unacknowledged for that lane to apply.
    """
    if _authority is None:
        return
    try:
        await deliver_funder_events(sessions, _authority, tenant_id=tenant_id, attempt_id=attempt_id)
    except Exception:  # noqa: BLE001 - the outcome is durable; the scheduled lane owns recovery
        get_logger().warning(
            "Immediate budget outcome delivery unavailable; the scheduled delivery lane will apply it",
            event="funder_immediate_delivery_unavailable",
            data={"tenant_id": tenant_id, "attempt_id": str(attempt_id)},
            exc_info=True,
        )


async def start_funder_runtime() -> None:
    global _authority, _pool_owner
    if _authority is not None or _pool_owner is not None:
        raise RuntimeError("Funder admission pool already has a lifecycle owner")
    log_data = {"chat_budget_enforcement_enabled": config.AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED}
    get_logger().info(
        "Chat budget enforcement configuration loaded; budget readiness is checked separately",
        event="chat_budget_enforcement_configured",
        data=log_data,
    )
    try:
        if not config.REDIS_URL:
            raise AuthorityUnavailable("Redis admission requires REDIS_URL")
        owner = FunderRedisAuthority.connect(
            config.REDIS_URL, max_connections=config.AGENTFLOW_BUDGET_REDIS_MAX_CONNECTIONS
        )
        _authority = await owner.__aenter__()
        _pool_owner = owner
        get_logger().info(
            "Budget Redis connection ready; tenant enrollment is checked separately",
            event="chat_budget_runtime_ready",
            data={**log_data, "redis_ready": True},
        )
    except AuthorityUnavailable:
        get_logger().warning(
            "Budget Redis startup unavailable",
            event="chat_budget_runtime_unavailable",
            data={**log_data, "redis_ready": False},
        )
        if config.AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED:
            raise


async def close_funder_runtime() -> None:
    global _authority, _pool_owner
    owner = _pool_owner
    _authority = None
    _pool_owner = None
    if owner is not None:
        await owner.__aexit__(None, None, None)


async def load_runtime_fence(sessions: SessionFactory, *, context: BudgetContext, instant: datetime) -> FunderFence:
    tenant = get_current_tenant()
    require_tenant(tenant)
    if tenant is None:
        raise AuthorityUnavailable("Budget admission requires a tenant database")
    async with bounded_session(sessions) as session:
        row = (
            (
                await session.execute(
                    sa.text("""
            SELECT tenant_name, environment, shard_key, subject_key, period_start,
                generation, policy_digest, cap_usd, status, epoch, policy_template_id, has_cap_override,
                (lease_token IS NULL AND NOT legacy_dirty AND lease_until > now()) AS first_use_pending
            FROM funder_authorities WHERE tenant_name=:tenant AND subject_key=:subject AND period_start=:period
        """),
                    {
                        "tenant": tenant,
                        "subject": canonical_budget_subject_key(context),
                        "period": BudgetPeriod.from_instant(instant).period_start,
                    },
                )
            )
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise AuthorityNotEnrolled(
            "No budget authority is enrolled for the current month; activation is required before dispatch"
        )
    if row["status"] != "active":
        if row["status"] == "rebuilding" and row["first_use_pending"]:
            raise AuthorityInitializing("Budget first-use initialization is pending")
        raise AuthorityUnavailable("Budget authority is awaiting cutover or recovery; retry after it completes")
    if row["policy_template_id"] != context.policy_template_id or row["has_cap_override"] != (
        context.allowance_override_usd is not None
    ):
        raise AuthorityUnavailable("Budget context and enrolled policy source differ; refresh the scope")
    if context.allowance_override_usd is not None and row["cap_usd"] != context.allowance_override_usd:
        raise AuthorityUnavailable("Budget override changed; refresh the scope before dispatch")
    fence = fence_from_row(row)
    if fence.shard != TenantShardIdentity.from_tenant_database(
        environment=config.settings.ENVIRONMENT, tenant_database=tenant
    ):
        raise AuthorityUnavailable("Budget authority belongs to a different runtime shard")
    return fence
