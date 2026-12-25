"""Open an unused user or run exposure projection on admission, without a ledger scan.

The recovery worker publishes complete baselines from history. A tenant month
(user projection) or tenant (run projection) with no exposure-bearing attempt
and no attributed ledger spend has an exactly empty baseline, so admission may
publish that empty projection itself instead of refusing the first call until
the worker's next pass. Any recorded exposure leaves publication to the worker.

While a projection is missing every member reservation fails, so no attempt can
reach a dispatchable phase between the emptiness check and the publish CAS.
"""

from datetime import date

import sqlalchemy as sa

from agentflow_core.budget.funder_authority import FunderRedisAuthority
from agentflow_core.budget.funder_delivery import SessionFactory, bounded_session, require_tenant
from agentflow_core.budget.identity import TenantShardIdentity
from agentflow_core.budget.run_budget import RunCounter, RunRedisCounter
from agentflow_core.budget.user_redis import UserCounter, UserRedisCounter
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_principals import BOT_PRINCIPAL_SQL_PATTERNS

logger = get_logger()

_EXPOSED_PHASES = "('dispatchable','unknown','settled')"

_USER_EXPOSURE_EXISTS = sa.text(
    f"""
    SELECT EXISTS(
        SELECT 1 FROM provider_attempt_evidence p
        WHERE p.tenant_name=:tenant AND p.phase IN {_EXPOSED_PHASES}
            AND (coalesce(p.budget_period_start, date_trunc('month',p.created_at AT TIME ZONE 'UTC')::date)=:period
                 OR EXISTS(SELECT 1 FROM funder_attempt_bindings b
                           WHERE b.attempt_id=p.attempt_id AND b.period_start=:period))
            AND (p.evidence #>> '{{dispatch_evidence,funding,principal_type}}'='human'
                 OR (p.evidence #>> '{{dispatch_evidence,funding,principal_type}}'='service'
                     AND p.evidence #>> '{{dispatch_evidence,funding,user_id}}'
                         LIKE ANY(CAST(:bot_patterns AS text[]))))
    ) OR EXISTS(
        SELECT 1 FROM llm_usage_events u
        WHERE u.tenant_name=:tenant AND u.user_id IS NOT NULL
            AND (u.principal_type='human' OR u.principal_type IS NULL
                 OR (u.principal_type='service' AND u.user_id LIKE ANY(CAST(:bot_patterns AS text[]))))
            AND coalesce(u.budget_period_start, date_trunc('month',u.created_at AT TIME ZONE 'UTC')::date)=:period
    )
    """  # noqa: S608  # QRY-5[module-constant]: `_EXPOSED_PHASES` is a module-level literal phase list
)

_RUN_EXPOSURE_EXISTS = sa.text(
    f"""
    SELECT EXISTS(
        SELECT 1 FROM provider_attempt_evidence p
        WHERE p.tenant_name=:tenant AND p.phase IN {_EXPOSED_PHASES}
            AND (p.evidence #>> '{{dispatch_evidence,funding,run_budget,run_id}}') IS NOT NULL
    )
    """  # noqa: S608  # QRY-5[module-constant]: `_EXPOSED_PHASES` is a module-level literal phase list
)


async def open_unused_user_projection(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    *,
    tenant_id: str,
    shard: TenantShardIdentity,
    period_start: date,
) -> bool:
    """Publish the empty user projection for an unused tenant month; False when history requires the worker."""
    require_tenant(tenant_id)
    async with bounded_session(sessions) as session:
        exposed = await session.scalar(
            _USER_EXPOSURE_EXISTS,
            {"tenant": tenant_id, "period": period_start, "bot_patterns": BOT_PRINCIPAL_SQL_PATTERNS},
        )
    if exposed:
        return False
    published = await UserRedisCounter(authority.redis).publish(
        UserCounter(shard, period_start, "baseline"), expected_revision=None, balances={}, attempts={}
    )
    logger.info(
        "Unused user exposure projection opened on first use",
        event="user_budget_projection_first_use",
        data={"tenant_id": tenant_id, "period": str(period_start), "published": published},
    )
    return True


async def open_unused_run_projection(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    *,
    tenant_id: str,
    shard: TenantShardIdentity,
) -> bool:
    """Publish the empty run projection for a tenant with no run exposure; False when history requires the worker."""
    require_tenant(tenant_id)
    async with bounded_session(sessions) as session:
        exposed = await session.scalar(_RUN_EXPOSURE_EXISTS, {"tenant": tenant_id})
    if exposed:
        return False
    published = await RunRedisCounter(authority.redis).publish(
        RunCounter(shard, "baseline"), expected_revision=None, balances={}, attempts={}
    )
    logger.info(
        "Unused run exposure projection opened on first use",
        event="run_budget_projection_first_use",
        data={"tenant_id": tenant_id, "published": published},
    )
    return True
