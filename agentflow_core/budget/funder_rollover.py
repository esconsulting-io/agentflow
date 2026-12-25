"""Bounded month rollover for enrolled funders, never new identities."""

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import time
import uuid

import sqlalchemy as sa

from agentflow_core.budget.active_policy import get_active_budget_policy_in_session
from agentflow_core.budget.contributed_context import resolve_scoped_budget_funding
from agentflow_core.budget.funder_authority import AuthorityUnavailable, FunderRedisAuthority
from agentflow_core.budget.funder_delivery import SessionFactory, bounded_session, fence_from_row, require_tenant
from agentflow_core.budget.funder_enrollment import enroll_funder, resolve_tenant_budget_context
from agentflow_core.budget.funder_rebuild import RebuildPending
from agentflow_core.budget.funder_reconciliation import RECONCILIATION_ACTOR
from agentflow_core.budget.identity import BudgetPeriod, TenantShardIdentity, canonical_budget_subject_key_for
from agentflow_core.config.settings import settings as config
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_context import BudgetContext
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.usage_contracts.canonical_json import canonical_json_digest

logger = get_logger()


async def roll_over_due_funders(
    sessions: SessionFactory, authority: FunderRedisAuthority, *, instant: datetime | None = None
) -> dict[str, int]:
    """Reuse reviewed enrollment, revalidate current caps, retain prior-month state.

    Advance only funding identities that are already enrolled.
    Unresolved current-month accounting still blocks. Interrupted rebuilds
    belong to the reconciliation worker and resume through its existing lane.
    """
    tenant = get_current_tenant()
    require_tenant(tenant)
    if tenant is None:
        raise AuthorityUnavailable("Month rollover requires a tenant database")
    runtime_shard = TenantShardIdentity.from_tenant_database(environment=config.ENVIRONMENT, tenant_database=tenant)
    period = BudgetPeriod.from_instant(instant or datetime.now(timezone.utc)).period_start
    async with bounded_session(sessions) as session:
        # Check even when no month is due. A misconfigured worker must not report
        # a successful empty poll while the web process rejects the same shard.
        mismatch = await session.scalar(
            sa.text("""SELECT 1 FROM funder_authorities
                WHERE tenant_name=:tenant AND status<>'retired'
                    AND (environment<>:environment OR shard_key<>:shard_key) LIMIT 1"""),
            {"tenant": tenant, "environment": runtime_shard.environment, "shard_key": runtime_shard.tenant_shard_key},
        )
        if mismatch:
            raise AuthorityUnavailable(
                "Budget authority belongs to a different runtime shard; align worker and authority configuration"
            )
        rows = (
            (
                await session.execute(
                    sa.text("""
            WITH latest AS (
                SELECT DISTINCT ON (subject_key) * FROM funder_authorities
                WHERE tenant_name=:tenant AND period_start<:period
                ORDER BY subject_key,period_start DESC
            ) SELECT a.* FROM latest a
            WHERE a.status='active' AND a.environment=:environment
                AND NOT EXISTS(SELECT 1 FROM funder_authorities current
                    WHERE current.tenant_name=a.tenant_name AND current.subject_key=a.subject_key
                        AND current.period_start=:period)
            ORDER BY a.rollover_checked_at NULLS FIRST,a.subject_key LIMIT 10
        """),
                    {"tenant": tenant, "period": period, "environment": runtime_shard.environment},
                )
            )
            .mappings()
            .all()
        )
    results: dict[str, int] = {}
    deadline = time.monotonic() + 20
    for row in rows:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            async with asyncio.timeout(remaining):
                async with bounded_session(sessions) as session:
                    await session.execute(
                        sa.text("""UPDATE funder_authorities SET rollover_checked_at=now()
                        WHERE tenant_name=:tenant AND subject_key=:subject AND period_start=:old_period"""),
                        {"tenant": tenant, "subject": row["subject_key"], "old_period": row["period_start"]},
                    )
                    await session.commit()
                async with bounded_session(sessions) as session:
                    policy = await get_active_budget_policy_in_session(session, policy_id=row["policy_template_id"])
                    cap = policy.document.monthly_cap_usd
                    owner = None
                    if row["cap_scope_provider"] is not None:
                        owner = ScopeRef(
                            provider=row["cap_scope_provider"],
                            scope_type=row["cap_scope_type"],
                            scope_id=row["cap_scope_id"],
                        )
                        document = await session.scalar(
                            sa.text("""SELECT override_document FROM scoped_config_overrides
                            WHERE provider=:provider AND scope_type=:type AND scope_id=:id"""),
                            {"provider": owner.provider, "type": owner.scope_type, "id": owner.scope_id},
                        )
                        definition = resolve_scoped_budget_funding(
                            scope=owner, document=(document or {}).get("budget") or {}
                        )

                        subject = next(
                            (
                                subject
                                for subject in definition.subjects
                                if canonical_budget_subject_key_for(subject, context_provider=owner.provider)
                                == row["subject_key"]
                            ),
                            None,
                        )
                        if subject is None:
                            raise AuthorityUnavailable("Retained scope no longer funds this subject")
                        context = BudgetContext(
                            provider=owner.provider,
                            funderSubject=subject,
                            policyTemplateId=definition.policy_template_id,
                            overridePath=(owner,),
                            allowanceOverrideUsd=definition.allowance_override_usd,
                            allowanceOverrideScope=owner if definition.allowance_override_usd is not None else None,
                            allowanceSourceVersion=canonical_json_digest(document)
                            if definition.allowance_override_usd is not None
                            else None,
                        )
                        if definition.allowance_override_usd is not None:
                            cap = definition.allowance_override_usd
                    elif row["has_cap_override"]:
                        raise AuthorityUnavailable("Month rollover requires the retained cap-owning scope")
                    else:
                        context = await resolve_tenant_budget_context()
                    await session.commit()
                target = replace(
                    fence_from_row(row),
                    period_start=period,
                    generation=uuid.uuid4(),
                    policy_digest=policy.digest,
                    cap_usd=cap,
                )

                await enroll_funder(
                    sessions,
                    authority,
                    target,
                    actor=RECONCILIATION_ACTOR,
                    reason="Automatic month rollover of explicitly enrolled funder",
                    context=context,
                    include_unscoped=row["include_unscoped"],
                )
                outcome = "opened"
        except RebuildPending:
            outcome = "checkpointed"
        except Exception:
            logger.error(
                "Funder month rollover remains closed",
                event="budget.funder_rollover.closed",
                data={"tenant": tenant, "subject": row["subject_key"], "period": str(period)},
                exc_info=True,
            )
            outcome = "unavailable"
        results[outcome] = results.get(outcome, 0) + 1
    return results
