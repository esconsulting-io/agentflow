"""Open an unused funding pool from saved policy, without ledger replay or discovery.

The durable row is the distinction between a new pool and lost Redis state.
Existing evidence requires recovery, never zero initialization. A pool-local
insertion barrier closes the absence-check race with concurrent/old writers.
"""

import asyncio
from datetime import datetime
from decimal import Decimal
import uuid

from redis.exceptions import RedisError
import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from config import settings as config
from framework.budget.context import BudgetContext
from framework.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderRedisAuthority, usd_units
from framework.budget.funder_delivery import SessionFactory, bounded_session, require_tenant
from framework.budget.identity import BudgetPeriod, TenantShardIdentity, canonical_budget_subject_key
from framework.budget.policy import require_single_funder_policy
from framework.budget.policy_initialization import (
    BudgetPolicyInitializationConflict,
    initialize_budget_policies_in_session,
)
from framework.budget.policy_store import (
    BudgetPolicyNotProvisionedError,
    get_active_budget_policy_in_session,
    registered_budget_policy_default,
)
from framework.database.connection import get_current_tenant
from framework.logging.enhanced_logger import get_logger

_OPEN_EMPTY = """
if redis.call('EXISTS', KEYS[1], KEYS[2]) ~= 0 then return 0 end
redis.call('HSET', KEYS[1], 'schema', '1', 'generation', ARGV[1], 'policy', ARGV[2],
    'cap', ARGV[3], 'settled', '0', 'reserved', '0', 'active', '0')
return 1
"""


class _EnrollmentRequired(AuthorityUnavailable):
    """Existing accounting must be enrolled by the financial worker."""


async def ensure_runtime_fence(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    *,
    context: BudgetContext,
    instant: datetime,
    explicit_enrollment: bool = False,
) -> FunderFence:
    """Warm calls keep the existing point lookup; only absent pools initialize.

    ``explicit_enrollment`` is an administrator's decision that ``context`` now
    funds the tenant, including core funding after an extension was withdrawn.
    """
    from framework.budget.funder_runtime import (
        AuthorityInitializing,
        AuthorityNotEnrolled,
        claim_funding_provider,
        load_runtime_fence,
    )

    tenant = get_current_tenant()
    require_tenant(tenant)
    assert tenant is not None
    if explicit_enrollment:
        async with bounded_session(sessions) as session:
            await claim_funding_provider(session, tenant=tenant, context=context, explicit=True)
            await session.commit()
    try:
        return await load_runtime_fence(sessions, context=context, instant=instant)
    except (AuthorityNotEnrolled, AuthorityInitializing):
        pass
    identity = FunderFence(
        TenantShardIdentity.from_tenant_database(environment=config.settings.ENVIRONMENT, tenant_database=tenant),
        canonical_budget_subject_key(context),
        BudgetPeriod.from_instant(instant).period_start,
        uuid.uuid4(),
        "0" * 64,
        Decimal(0),
    )
    data = {
        "tenant_name": tenant,
        "subject_key": identity.subject_key,
        "period_start": str(identity.period_start),
        "chat_budget_enforcement_enabled": config.AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED,
    }
    try:
        # No SQL connection is held while another replica opens this pool.
        # Expiry never authorizes resetting state: durable uniqueness plus the
        # generation/epoch checks below remain the ownership fence.
        async with asyncio.timeout(10):
            async with authority.redis.lock(
                f"{identity.prefix}:first-use", timeout=15, blocking_timeout=8, thread_local=False
            ):
                try:
                    return await load_runtime_fence(sessions, context=context, instant=instant)
                except AuthorityNotEnrolled:
                    pass
                get_logger().info("Initializing unused funding pool", event="budget.first_use.started", data=data)
                fence = await _create_empty_pool(sessions, identity, context=context, tenant=tenant)
                opened = await authority.redis.eval(
                    _OPEN_EMPTY,
                    2,
                    fence.state_key,
                    f"{fence.prefix}:recovery",
                    str(fence.generation),
                    fence.policy_digest,
                    str(usd_units(fence.cap_usd)),
                )
                if opened != 1:
                    raise AuthorityUnavailable(
                        "First-use initialization refuses existing Redis state; recovery required"
                    )
                async with bounded_session(sessions) as session:
                    changed = await session.scalar(
                        sa.text("""
                        UPDATE funder_authorities SET status='active', lease_until=NULL,
                            lease_token=NULL, reconciled_at=now()
                        WHERE tenant_name=:tenant AND subject_key=:subject AND period_start=:period
                            AND generation=:generation AND epoch=0 AND status='rebuilding'
                            AND NOT legacy_dirty AND legacy_revision=0
                            AND policy_digest=:policy AND cap_usd=:cap
                        RETURNING subject_key
                    """),
                        {
                            "tenant": tenant,
                            "subject": fence.subject_key,
                            "period": fence.period_start,
                            "generation": fence.generation,
                            "policy": fence.policy_digest,
                            "cap": fence.cap_usd,
                        },
                    )
                    if changed is None:
                        raise AuthorityUnavailable("First-use initialization lost ownership; recovery required")
                    await session.commit()
                get_logger().info(
                    "Unused funding pool initialized from saved policy",
                    event="budget.first_use.ready",
                    data={
                        **data,
                        "generation": str(fence.generation),
                        "cap_usd": str(fence.cap_usd),
                        "settled_usd": "0",
                    },
                )
                return fence
    except (
        AuthorityUnavailable,
        TimeoutError,
        RedisError,
        SQLAlchemyError,
        BudgetPolicyNotProvisionedError,
        BudgetPolicyInitializationConflict,
        ValueError,
    ) as exc:
        if isinstance(exc, (_EnrollmentRequired, BudgetPolicyNotProvisionedError)):
            from framework.budget.funder_enrollment_requests import request_funder_enrollment

            # The first-use transaction/lock has unwound. Publish only contexts
            # that require worker enrollment; a fresh pool has already returned.
            try:
                await request_funder_enrollment(sessions, context=context, period_start=identity.period_start)
            except (SQLAlchemyError, TimeoutError) as queue_error:
                raise AuthorityUnavailable(
                    "Budget enrollment request unavailable; retry initialization"
                ) from queue_error
        get_logger().warning(
            "First-use budget initialization unavailable",
            event="budget.first_use.unavailable",
            data={**data, "error_type": type(exc).__name__},
        )
        if isinstance(exc, _EnrollmentRequired):
            raise AuthorityUnavailable(str(exc)) from exc
        if isinstance(exc, AuthorityUnavailable):
            raise
        raise AuthorityUnavailable("First-use budget initialization unavailable; retry or inspect recovery") from exc


async def _create_empty_pool(
    sessions: SessionFactory, identity: FunderFence, *, context: BudgetContext, tenant: str
) -> FunderFence:
    from framework.budget.funder_runtime import claim_funding_provider

    include_unscoped = context.funder_subject.subject_type == "tenant"
    owner = context.allowance_override_scope or (
        context.override_path[-1] if context.override_path and not include_unscoped else None
    )
    params = {
        "tenant": tenant,
        "subject": identity.subject_key,
        "period": identity.period_start,
        "unscoped": include_unscoped,
    }
    async with bounded_session(sessions) as session:
        # Match scope editor -> policy editor -> authority ordering.
        if owner is not None:
            from framework.budget.identity import canonical_budget_subject_key_for
            from framework.extensions.budget_context import resolve_scoped_budget_funding
            from framework.services.scoped_config_override_service import ScopedConfigOverrideService

            await ScopedConfigOverrideService._lock(session, owner.provider, owner.scope_type, owner.scope_id)
            document = await session.scalar(
                sa.text("""SELECT override_document FROM scoped_config_overrides
                WHERE provider=:provider AND scope_type=:type AND scope_id=:id"""),
                {"provider": owner.provider, "type": owner.scope_type, "id": owner.scope_id},
            )
            definition = resolve_scoped_budget_funding(scope=owner, document=(document or {}).get("budget") or {})
            if (
                identity.subject_key
                not in {
                    canonical_budget_subject_key_for(subject, context_provider=context.provider)
                    for subject in definition.subjects
                }
                or definition.policy_template_id != context.policy_template_id
                or definition.allowance_override_usd != context.allowance_override_usd
            ):
                raise AuthorityUnavailable("First-use budget context changed; refresh the scope")
        elif context.allowance_override_usd is not None:
            raise AuthorityUnavailable("First-use budget override requires its owning scope")
        await session.execute(
            sa.text("SELECT policy_id FROM budget_policy_active WHERE policy_id=:id FOR UPDATE"),
            {"id": context.policy_template_id},
        )
        try:
            policy = await get_active_budget_policy_in_session(session, policy_id=context.policy_template_id)
        except BudgetPolicyNotProvisionedError:
            # Reuse bootstrap's checked contract: never recreate version 1 over retained history.
            await initialize_budget_policies_in_session(
                session,
                ((context.policy_template_id, registered_budget_policy_default(context.policy_template_id)),),
            )
            # Initialization may have waited for another creator while the pointer was absent.
            # Lock it now, then read the joined version separately so an admin edit cannot miss this pool.
            await session.execute(
                sa.text("SELECT policy_id FROM budget_policy_active WHERE policy_id=:id FOR UPDATE"),
                {"id": context.policy_template_id},
            )
            policy = await get_active_budget_policy_in_session(session, policy_id=context.policy_template_id)
        require_single_funder_policy(policy.document)
        cap = (
            context.allowance_override_usd
            if context.allowance_override_usd is not None
            else policy.document.monthly_cap_usd
        )
        fence = FunderFence(
            identity.shard, identity.subject_key, identity.period_start, identity.generation, policy.digest, cap
        )
        # Shared writer barriers are database triggers, so older app replicas
        # also participate. These locks cover this pool only, not tenant tables.
        await session.execute(sa.text("SELECT lock_funder_first_use(:tenant,:subject,:period,true)"), params)
        if include_unscoped:
            await session.execute(sa.text("SELECT lock_funder_first_use(:tenant,NULL,:period,true)"), params)
        prior = await session.scalar(
            sa.text("""
            SELECT EXISTS(SELECT 1 FROM provider_attempt_evidence
                WHERE tenant_name=:tenant AND budget_subject_key=:subject
                AND coalesce(budget_period_start,date_trunc('month',created_at AT TIME ZONE 'UTC')::date)=:period)
            OR EXISTS(SELECT 1 FROM llm_usage_events WHERE tenant_name=:tenant
                AND (budget_subject_key=:subject OR (:unscoped AND budget_subject_key IS NULL))
                AND coalesce(budget_period_start,date_trunc('month',created_at AT TIME ZONE 'UTC')::date)=:period)
            OR EXISTS(SELECT 1 FROM persistence_outbox WHERE handler='record_llm_usage'
                AND (usage_budget_subject_key=:subject OR (:unscoped AND usage_budget_subject_key IS NULL))
                AND (coalesce(usage_budget_period_start,
                    date_trunc('month',usage_created_at AT TIME ZONE 'UTC')::date)=:period
                    OR (usage_budget_period_start IS NULL AND usage_created_at IS NULL)))
        """),
            params,
        )
        if prior:
            raise _EnrollmentRequired("Existing accounting requires recovery; zero initialization refused")
        await claim_funding_provider(session, tenant=tenant, context=context, explicit=False)
        await session.execute(
            sa.text("""
            INSERT INTO funder_authorities(subject_key,period_start,tenant_name,environment,shard_key,
                generation,policy_digest,cap_usd,status,track_legacy,include_unscoped,
                policy_template_id,has_cap_override,cap_scope_provider,cap_scope_type,cap_scope_id,
                unscoped_provider,lease_until)
            VALUES(:subject,:period,:tenant,:environment,:shard,:generation,:policy,:cap,'rebuilding',true,:unscoped,
                :template,:override,:scope_provider,:scope_type,:scope_id,:unscoped_provider,
                clock_timestamp()+interval '15 seconds')
        """),
            {
                **params,
                "environment": fence.shard.environment,
                "shard": fence.shard.tenant_shard_key,
                "generation": fence.generation,
                "policy": fence.policy_digest,
                "cap": fence.cap_usd,
                "template": context.policy_template_id,
                "override": context.allowance_override_usd is not None,
                "scope_provider": owner.provider if owner else None,
                "scope_type": owner.scope_type if owner else None,
                "scope_id": owner.scope_id if owner else None,
                "unscoped_provider": context.provider if include_unscoped else None,
            },
        )
        await session.commit()
    return fence
