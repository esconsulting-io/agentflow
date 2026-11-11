"""Worker-owned historical user and run exposure reads; never called by admission."""

from collections import defaultdict
from datetime import date
from decimal import Decimal

import sqlalchemy as sa

from framework.budget.funder_authority import AuthorityUnavailable, FunderRedisAuthority, usd_units
from framework.budget.funder_delivery import SessionFactory, bounded_session, require_tenant
from framework.budget.funder_rebuild import require_recovery_role
from framework.budget.identity import TenantShardIdentity
from framework.budget.policy import exact_usd
from framework.budget.principals import BOT_PRINCIPAL_SQL_PATTERNS
from framework.budget.run_budget import RunCounter, RunRedisCounter
from framework.budget.user_redis import UserCounter, UserRedisCounter
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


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
        cutoff_exists = await session.scalar(sa.text("SELECT to_regclass('legacy_attempt_cutoff') IS NOT NULL"))
        cutoff_filter = (
            "AND NOT EXISTS (SELECT 1 FROM legacy_attempt_cutoff c WHERE c.attempt_id=p.attempt_id)"
            if cutoff_exists
            else ""
        )
        rows = (
            (
                await session.execute(
                    sa.text(
                        """
            WITH bound AS (
                SELECT p.evidence #>> '{dispatch_evidence,funding,user_id}' AS user_id,
                    b.attempt_id, b.evidence_digest, b.ceiling_usd,
                    coalesce(e.sequence,0) AS sequence,
                    coalesce(e.budget_charge_usd,0) AS charge,
                    CASE WHEN e.sequence IS NULL THEN b.ceiling_usd ELSE 0 END AS reserved
                FROM funder_attempt_bindings b JOIN provider_attempt_evidence p USING(attempt_id)
                LEFT JOIN LATERAL (
                    SELECT sequence,budget_charge_usd FROM funder_delivery_events
                    WHERE attempt_id=b.attempt_id ORDER BY sequence DESC LIMIT 1
                ) e ON true
                WHERE p.tenant_name=:tenant AND b.period_start=:period
                    AND (p.evidence #>> '{dispatch_evidence,funding,principal_type}'='human'
                         OR (p.evidence #>> '{dispatch_evidence,funding,principal_type}'='service'
                             AND p.evidence #>> '{dispatch_evidence,funding,user_id}'
                                 LIKE ANY(CAST(:bot_patterns AS text[]))))
            ), unbound AS (
                SELECT p.evidence #>> '{dispatch_evidence,funding,user_id}' AS user_id,
                    p.attempt_id,p.evidence_digest,coalesce(h.exposure_usd,p.reserved_ceiling_usd) AS ceiling_usd,
                    0 AS sequence,0 AS charge,coalesce(h.exposure_usd,p.reserved_ceiling_usd) AS reserved
                FROM provider_attempt_evidence p
                LEFT JOIN historical_exposure_holds h ON h.attempt_id=p.attempt_id
                    AND h.tenant_name=:tenant AND h.period_start=:period AND h.evidence_digest=p.evidence_digest
                WHERE p.tenant_name=:tenant
                    AND coalesce(p.budget_period_start,
                        date_trunc('month',p.created_at AT TIME ZONE 'UTC')::date)=:period
                    AND (p.evidence #>> '{dispatch_evidence,funding,principal_type}'='human'
                         OR (p.evidence #>> '{dispatch_evidence,funding,principal_type}'='service'
                             AND p.evidence #>> '{dispatch_evidence,funding,user_id}'
                                 LIKE ANY(CAST(:bot_patterns AS text[]))))
                    AND p.phase IN ('dispatchable','unknown','settled')
                    AND NOT EXISTS(SELECT 1 FROM historical_exposure_exclusions x WHERE x.attempt_id=p.attempt_id
                        AND x.tenant_name=:tenant AND x.period_start=:period AND x.evidence_digest=p.evidence_digest)
                    AND NOT EXISTS(SELECT 1 FROM funder_attempt_bindings b WHERE b.attempt_id=p.attempt_id)
                    AND NOT EXISTS(SELECT 1 FROM llm_usage_events u WHERE u.provider_attempt_id=p.attempt_id)
                    """
                        + cutoff_filter
                        + """
            ), legacy AS (
                SELECT u.user_id, sum(u.total_cost_usd+coalesce(a.amount,0)) AS charge
                FROM llm_usage_events u
                LEFT JOIN (SELECT usage_event_id,sum(amount_usd) AS amount
                    FROM llm_usage_adjustments GROUP BY usage_event_id) a ON a.usage_event_id=u.id
                WHERE u.tenant_name=:tenant AND u.user_id IS NOT NULL
                    AND (u.principal_type='human' OR u.principal_type IS NULL
                         OR (u.principal_type='service' AND u.user_id LIKE ANY(CAST(:bot_patterns AS text[]))))
                    AND coalesce(u.budget_period_start,
                        date_trunc('month',u.created_at AT TIME ZONE 'UTC')::date)=:period
                    AND NOT EXISTS(SELECT 1 FROM funder_attempt_bindings b
                        WHERE b.attempt_id=u.provider_attempt_id)
                GROUP BY u.user_id
            )
            SELECT user_id,attempt_id,evidence_digest,ceiling_usd,sequence,charge,reserved FROM bound
            UNION ALL
            SELECT user_id,attempt_id,evidence_digest,ceiling_usd,sequence,charge,reserved FROM unbound
            UNION ALL
            SELECT user_id,NULL,NULL,0,0,charge,0 FROM legacy
        """
                    ),
                    {"tenant": tenant_id, "period": period_start, "bot_patterns": BOT_PRINCIPAL_SQL_PATTERNS},
                )
            )
            .mappings()
            .all()
        )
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
        if row["attempt_id"] is not None:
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

    Only enrolled attempts can hold a run reservation: admission enrolls before
    any Redis reserve. Each contributes its latest absolute charge or, with no
    outcome yet, its hold. Absent runs are zero once this baseline is published.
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
                    sa.text("""
            SELECT p.evidence #>> '{dispatch_evidence,funding,run_budget,run_id}' AS run_id,
                b.attempt_id, b.evidence_digest, b.ceiling_usd,
                coalesce(e.sequence,0) AS sequence, coalesce(e.budget_charge_usd,0) AS charge,
                CASE WHEN e.sequence IS NULL THEN b.ceiling_usd ELSE 0 END AS reserved
            FROM funder_attempt_bindings b JOIN provider_attempt_evidence p USING(attempt_id)
            LEFT JOIN LATERAL (
                SELECT sequence,budget_charge_usd FROM funder_delivery_events
                WHERE attempt_id=b.attempt_id ORDER BY sequence DESC LIMIT 1
            ) e ON true
            WHERE p.tenant_name=:tenant
                AND (p.evidence #>> '{dispatch_evidence,funding,run_budget,run_id}') IS NOT NULL
        """),
                    {"tenant": tenant_id},
                )
            )
            .mappings()
            .all()
        )
    balances: dict[str, tuple[Decimal, Decimal]] = defaultdict(lambda: (Decimal(0), Decimal(0)))
    attempts = {}
    for row in rows:
        run = RunCounter(shard, row["run_id"]).member_key
        settled, reserved = balances[run]
        balances[run] = (settled + row["charge"], reserved + row["reserved"])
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
