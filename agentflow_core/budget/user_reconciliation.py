"""Worker-owned historical user and run exposure reads; never called by admission."""

from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.budget.funder_authority import AuthorityUnavailable, FunderRedisAuthority
from agentflow_core.budget.funder_delivery import SessionFactory, bounded_session, require_tenant
from agentflow_core.budget.identity import TenantShardIdentity
from agentflow_core.budget.policy import exact_usd
from agentflow_core.budget.recovery_role import require_recovery_role
from agentflow_core.budget.run_budget import RunCounter, RunRedisCounter
from agentflow_core.budget.user_redis import UserCounter, UserRedisCounter
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_principals import BOT_PRINCIPAL_SQL_PATTERNS
from agentflow_core.utils.usd import usd_units

logger = get_logger()

# The closure protocol retains its completed rebuild token at the next epoch.
# Manual retirement, active holds and post-cutoff outcomes must keep their journals.
_RETIRED_JOURNAL_SQL = """
    (e.sequence IS NOT NULL AND a.status='retired' AND r.completed_at IS NOT NULL
     AND a.generation=r.generation AND a.epoch=r.epoch+1
     AND b.enrollment_order<=r.enrollment_cutoff
     AND e.sequence<=r.event_cutoff AND e.sequence<=a.replay_cutoff)
"""
_MEMBER_AUTHORITY_JOINS_SQL = """
    LEFT JOIN funder_authorities a ON a.subject_key=b.subject_key AND a.period_start=b.period_start
        AND a.tenant_name=:tenant
    LEFT JOIN funder_rebuild_runs r ON r.run_id=a.lease_token
"""
# Membership in the ``budget_opening_usage`` view (migration 0388), probed per usage event. The view's two arms are
# disjoint and each yields an event at most once, so this predicate selects exactly the view's events. Joining the
# view instead materializes every frozen opening receipt, and pre-aggregating ``llm_usage_adjustments`` reads the
# whole table, on every rebuild; this keeps the opening read proportional to the period's usage events.
_OPENING_USAGE_SQL = """
    (EXISTS (SELECT FROM budget_opening_receipts r WHERE r.usage_event_id=u.id)
     OR EXISTS (SELECT FROM budget_opening_attempts oa WHERE oa.attempt_id=u.provider_attempt_id))
"""


async def read_user_exposure_rows(session: AsyncSession, *, tenant_id: str, period_start: date) -> Sequence[RowMapping]:
    """Read the tenant month's bound-attempt and opening exposure rows that a user baseline is built from.

    One row per bound attempt of the period, plus one opening row per user. ``period_bindings`` is MATERIALIZED so
    the funding filter cannot be pushed into the evidence scan: TOASTed evidence is decoded only for this period's
    bindings, not for every attempt the tenant has made.
    """
    result = await session.execute(
        sa.text(
            f"""
            WITH period_bindings AS MATERIALIZED (
                SELECT b.attempt_id, b.subject_key, b.period_start, b.enrollment_order, b.evidence_digest,
                    b.ceiling_usd, p.evidence #> '{{dispatch_evidence,funding}}' AS funding
                FROM funder_attempt_bindings b JOIN provider_attempt_evidence p USING(attempt_id)
                WHERE p.tenant_name=:tenant AND b.period_start=:period
            ), bound AS (
                SELECT b.funding ->> 'user_id' AS user_id,
                    b.attempt_id, b.evidence_digest, b.ceiling_usd,
                    coalesce(e.sequence,0) AS sequence,
                    coalesce(e.budget_charge_usd,0) AS charge,
                    CASE WHEN e.sequence IS NULL THEN b.ceiling_usd ELSE 0 END AS reserved,
                    {_RETIRED_JOURNAL_SQL} AS retired_journal
                FROM period_bindings b
                LEFT JOIN LATERAL (
                    SELECT sequence,budget_charge_usd FROM funder_delivery_events
                    WHERE attempt_id=b.attempt_id ORDER BY sequence DESC LIMIT 1
                ) e ON true
                {_MEMBER_AUTHORITY_JOINS_SQL}
                WHERE b.funding ->> 'principal_type'='human'
                    OR (b.funding ->> 'principal_type'='service'
                        AND b.funding ->> 'user_id' LIKE ANY(CAST(:bot_patterns AS text[])))
            ), opening AS (
                SELECT u.user_id, sum(u.total_cost_usd+coalesce(
                    (SELECT sum(x.amount_usd) FROM llm_usage_adjustments x WHERE x.usage_event_id=u.id),0)) AS charge
                FROM llm_usage_events u
                WHERE u.tenant_name=:tenant AND u.user_id IS NOT NULL
                    AND (u.principal_type='human' OR u.principal_type IS NULL
                         OR (u.principal_type='service' AND u.user_id LIKE ANY(CAST(:bot_patterns AS text[]))))
                    AND coalesce(u.budget_period_start,
                        date_trunc('month',u.created_at AT TIME ZONE 'UTC')::date)=:period
                    AND {_OPENING_USAGE_SQL}
                GROUP BY u.user_id
            )
            SELECT user_id,attempt_id,evidence_digest,ceiling_usd,sequence,charge,reserved,retired_journal FROM bound
            UNION ALL
            SELECT user_id,NULL,NULL,0,0,charge,0,false FROM opening
            """  # noqa: S608  # QRY-5[module-constant]: `_RETIRED_JOURNAL_SQL`/`_MEMBER_AUTHORITY_JOINS_SQL`/`_OPENING_USAGE_SQL` are module-level SQL fragments
        ),
        {"tenant": tenant_id, "period": period_start, "bot_patterns": BOT_PRINCIPAL_SQL_PATTERNS},
    )
    return result.mappings().all()


async def reconcile_users(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    *,
    tenant_id: str,
    shard: TenantShardIdentity,
    period_start: date,
) -> bool:
    """Stage a complete baseline; concurrent Redis mutations invalidate publication.

    Bound attempts contribute either their latest absolute charge or their hold,
    never both. Unbound historical ledger spend is attributed separately. Reading
    all users establishes absence as zero for future users in this tenant month.
    """
    require_tenant(tenant_id)
    if shard != TenantShardIdentity.from_tenant_database(environment=shard.environment, tenant_database=tenant_id):
        raise AuthorityUnavailable("User snapshot shard differs from active tenant")
    scope = UserCounter(shard, period_start, "baseline")
    projection = UserRedisCounter(authority.redis)
    revision = await projection.revision(scope)
    async with bounded_session(sessions) as session:
        await require_recovery_role(session)
        rows = await read_user_exposure_rows(session, tenant_id=tenant_id, period_start=period_start)
    balances = defaultdict(lambda: (Decimal(0), Decimal(0)))
    attempts = {}
    for row in rows:
        if not row["user_id"]:
            raise AuthorityUnavailable("Historical human funding lacks a user identity")
        if row["reserved"] is None:
            raise AuthorityUnavailable("User exposure lacks a captured reservation")
        user = UserCounter(shard, period_start, row["user_id"]).member_key
        settled, reserved = balances[user]
        balances[user] = (settled + row["charge"], reserved + row["reserved"])
        if row["attempt_id"] is not None and not row["retired_journal"]:
            attempts[str(row["attempt_id"])] = (
                user,
                row["evidence_digest"],
                str(usd_units(row["ceiling_usd"])),
                str(row["sequence"]),
                str(usd_units(row["charge"])),
            )
    # Legacy receipts retain provider precision in PostgreSQL. Round the
    # aggregate up only at the eight-decimal budget projection boundary.
    budget_balances = {user: (exact_usd(settled), reserved) for user, (settled, reserved) in balances.items()}
    published = await projection.publish(scope, expected_revision=revision, balances=budget_balances, attempts=attempts)
    logger.info(
        "User exposure baseline publication completed",
        event="user_budget_redis_reconciliation",
        data={
            "tenant_id": tenant_id,
            "period": str(period_start),
            "published": published,
            "users": len(balances),
            "attempts": len(attempts),
        },
    )
    return published


async def reconcile_runs(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    *,
    tenant_id: str,
    shard: TenantShardIdentity,
) -> bool:
    """Stage the complete tenant run baseline from the same bindings and outcomes as users.

    Each enrolled attempt contributes its latest absolute charge. One with no
    outcome yet is journaled at zero, so its charge applies once when it settles.
    Absent runs are zero once this baseline is published.
    """
    require_tenant(tenant_id)
    if shard != TenantShardIdentity.from_tenant_database(environment=shard.environment, tenant_database=tenant_id):
        raise AuthorityUnavailable("Run snapshot shard differs from active tenant")
    scope = RunCounter(shard, "baseline")
    projection = RunRedisCounter(authority.redis)
    revision = await projection.revision(scope)
    async with bounded_session(sessions) as session:
        await require_recovery_role(session)
        rows = (
            (
                await session.execute(
                    sa.text(
                        f"""
            SELECT p.evidence #>> '{{dispatch_evidence,funding,run_budget,run_id}}' AS run_id,
                b.attempt_id, b.evidence_digest, b.ceiling_usd,
                coalesce(e.sequence,0) AS sequence, coalesce(e.budget_charge_usd,0) AS charge,
                {_RETIRED_JOURNAL_SQL} AS retired_journal
            FROM funder_attempt_bindings b JOIN provider_attempt_evidence p USING(attempt_id)
            LEFT JOIN LATERAL (
                SELECT sequence,budget_charge_usd FROM funder_delivery_events
                WHERE attempt_id=b.attempt_id ORDER BY sequence DESC LIMIT 1
            ) e ON true
            {_MEMBER_AUTHORITY_JOINS_SQL}
            WHERE p.tenant_name=:tenant
                AND (p.evidence #>> '{{dispatch_evidence,funding,run_budget,run_id}}') IS NOT NULL
        """  # noqa: S608  # QRY-5[module-constant]: `_RETIRED_JOURNAL_SQL`/`_MEMBER_AUTHORITY_JOINS_SQL` are module-level SQL fragments
                    ),
                    {"tenant": tenant_id},
                )
            )
            .mappings()
            .all()
        )
    balances = defaultdict(lambda: (Decimal(0), Decimal(0)))
    attempts = {}
    for row in rows:
        run = RunCounter(shard, row["run_id"]).member_key
        settled, reserved = balances[run]
        balances[run] = (settled + row["charge"], reserved + (row["ceiling_usd"] if not row["sequence"] else 0))
        if row["retired_journal"]:
            continue
        attempts[str(row["attempt_id"])] = (
            run,
            row["evidence_digest"],
            str(usd_units(row["ceiling_usd"])),
            str(row["sequence"]),
            str(usd_units(row["charge"])),
        )
    published = await projection.publish(scope, expected_revision=revision, balances=balances, attempts=attempts)
    logger.info(
        "Run exposure baseline publication completed",
        event="run_budget_redis_reconciliation",
        data={"tenant_id": tenant_id, "published": published, "runs": len(balances), "attempts": len(attempts)},
    )
    return published
