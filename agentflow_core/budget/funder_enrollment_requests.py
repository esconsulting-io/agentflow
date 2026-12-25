"""Trusted first-use paths make missing scoped funders visible to recovery.

Only the financial worker replays accounting. Requests retain identity, never a
client-supplied cap or permission to dispatch. The extension re-resolves the path
before enrollment revalidates its cap owner under the policy and authority locks.
"""

import asyncio
from datetime import date
from decimal import Decimal
import time
import uuid

import sqlalchemy as sa

from agentflow_core.budget.contributed_context import resolve_budget_primary_context
from agentflow_core.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderRedisAuthority
from agentflow_core.budget.funder_delivery import SessionFactory, bounded_session, require_tenant
from agentflow_core.budget.funder_enrollment import reconcile_missing_funder
from agentflow_core.budget.funder_reconciliation import RECONCILIATION_ACTOR
from agentflow_core.budget.identity import TenantShardIdentity, canonical_budget_subject_key
from agentflow_core.budget.recovery_role import require_recovery_role
from agentflow_core.config.settings import settings as config
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.database.queue_claim import skip_locked_claim
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_context import BudgetContext
from agentflow_core.plugins.contracts import AuthPrincipal, ScopeOption, ScopePath
from agentflow_core.plugins.registry import DEFAULT_PROVIDER_ID
from agentflow_core.security.redaction import redact_text

logger = get_logger()


async def request_funder_enrollment(sessions: SessionFactory, *, context: BudgetContext, period_start: date) -> None:
    """One idempotent write per missing funder; never replay on a request."""
    tenant = get_current_tenant()
    require_tenant(tenant)
    assert tenant is not None
    subject = canonical_budget_subject_key(context)
    # Reporting/actor/guardrail identities and captured allowances are not needed
    # for enrollment. Current policy and cap are resolved by the worker.
    identity = BudgetContext(
        provider=context.provider,
        funderSubject=context.funder_subject.model_copy(update={"display_name": None}),
        policyTemplateId=context.policy_template_id,
        overridePath=context.override_path,
    )
    async with bounded_session(sessions) as session:
        saved = await session.scalar(
            sa.text("""
            INSERT INTO funder_enrollment_requests(tenant_name,subject_key,period_start,environment,context)
            VALUES(:tenant,:subject,:period,:environment,CAST(:context AS jsonb))
            ON CONFLICT(tenant_name,subject_key,period_start) DO UPDATE SET
                context=CASE WHEN funder_enrollment_requests.lease_until>clock_timestamp()
                    THEN funder_enrollment_requests.context ELSE EXCLUDED.context END
            WHERE funder_enrollment_requests.environment=EXCLUDED.environment
            RETURNING subject_key
        """),
            {
                "tenant": tenant,
                "subject": subject,
                "period": period_start,
                "environment": config.ENVIRONMENT,
                "context": identity.model_dump_json(by_alias=True),
            },
        )
        if saved is None:
            raise AuthorityUnavailable("Budget enrollment request belongs to a different environment")
        await session.commit()


async def reconcile_requested_funders(sessions: SessionFactory, authority: FunderRedisAuthority) -> dict[str, int]:
    """Claim at most ten contexts; reconcile one page each within twenty seconds.

    Claim leases prevent concurrent replicas from duplicating context discovery.
    Enrollment and rebuild generation/epoch fences remain authoritative
    after a lease expires. Failed contexts rotate behind others and retain their
    reason for inspection; no all-account directory scan or provider call occurs.
    """

    tenant = get_current_tenant()
    require_tenant(tenant)
    assert tenant is not None
    token = uuid.uuid4()
    async with bounded_session(sessions) as session:
        await require_recovery_role(session)
        rows = (
            (
                await session.execute(
                    skip_locked_claim("""
                WITH due AS (
                    SELECT tenant_name,subject_key,period_start FROM funder_enrollment_requests
                    WHERE tenant_name=:tenant AND environment=:environment AND next_run_at<=clock_timestamp()
                        AND (lease_until IS NULL OR lease_until<=clock_timestamp())
                    ORDER BY next_run_at,subject_key LIMIT 10 FOR UPDATE SKIP LOCKED
                )
                UPDATE funder_enrollment_requests r SET lease_token=:token,
                    lease_until=clock_timestamp()+interval '30 seconds'
                FROM due WHERE (r.tenant_name,r.subject_key,r.period_start)=
                    (due.tenant_name,due.subject_key,due.period_start)
                RETURNING r.subject_key,r.period_start,r.context
            """),
                    {"tenant": tenant, "environment": config.ENVIRONMENT, "token": token},
                )
            )
            .mappings()
            .all()
        )
        await session.commit()
    results: dict[str, int] = {}
    deadline = time.monotonic() + 20
    for row in rows:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break  # Unstarted claims become eligible after their bounded lease.
        error = None
        try:
            async with asyncio.timeout(remaining):
                captured = BudgetContext.model_validate(row["context"])
                if canonical_budget_subject_key(captured) != row["subject_key"]:
                    raise AuthorityUnavailable("Budget enrollment identity differs from its request")
                path = (
                    ScopePath(
                        segments=tuple(
                            ScopeOption(ref=ref, display_name=ref.scope_id) for ref in captured.override_path
                        )
                    )
                    if captured.override_path
                    else None
                )
                context = await resolve_budget_primary_context(
                    principal=AuthPrincipal(
                        provider=DEFAULT_PROVIDER_ID,
                        issuer="agentflow-financial-worker",
                        subject=RECONCILIATION_ACTOR,
                        principal_type="service",
                        tenant_name=tenant,
                    ),
                    tenant_name=tenant,
                    scope_path=path,
                )
                if (
                    canonical_budget_subject_key(context) != row["subject_key"]
                    or context.override_path != captured.override_path
                    or context.policy_template_id != captured.policy_template_id
                    or (context.funder_subject.subject_type == "tenant" and context.funder_subject.subject_id != tenant)
                ):
                    raise AuthorityUnavailable("Budget enrollment funding path changed; refresh the selected scope")
                # Share first use's pool-local mutex, including requests left by
                # an earlier missing-policy attempt. This identity-only fence
                # supplies the canonical key; it never authorizes dispatch.
                identity = FunderFence(
                    TenantShardIdentity.from_tenant_database(environment=config.ENVIRONMENT, tenant_database=tenant),
                    row["subject_key"],
                    row["period_start"],
                    uuid.UUID(int=0),
                    "0" * 64,
                    Decimal(0),
                )
                async with authority.redis.lock(
                    f"{identity.prefix}:first-use", timeout=30, blocking_timeout=0, thread_local=False
                ):
                    outcome = await reconcile_missing_funder(
                        sessions, authority, context=context, period_start=row["period_start"]
                    )
        except Exception as exc:  # noqa: BLE001 - isolate each context; cancellation propagates
            logger.warning(
                "Funder enrollment reconciliation failed", event="budget.funder_enrollment_failed", exc_info=True
            )
            outcome = "blocked"
            error = redact_text(str(exc))[:512]
        results[outcome] = results.get(outcome, 0) + 1
        get_logger().info(
            "Scoped budget enrollment inspected",
            event="budget.scoped_enrollment.outcome",
            data={
                "tenant_name": tenant,
                "subject_key": row["subject_key"],
                "period_start": row["period_start"].isoformat(),
                "outcome": outcome,
                "error": error,
            },
        )
        async with bounded_session(sessions) as session:
            params = {"tenant": tenant, "subject": row["subject_key"], "period": row["period_start"], "token": token}
            if error is None:
                await session.execute(
                    sa.text("""DELETE FROM funder_enrollment_requests
                        WHERE tenant_name=:tenant AND subject_key=:subject AND period_start=:period
                            AND lease_token=:token"""),
                    params,
                )
            else:
                await session.execute(
                    sa.text("""UPDATE funder_enrollment_requests SET lease_token=NULL,lease_until=NULL,
                        next_run_at=clock_timestamp()+interval '1 minute',last_error=:error
                        WHERE tenant_name=:tenant AND subject_key=:subject AND period_start=:period
                            AND lease_token=:token"""),
                    {**params, "error": error},
                )
            await session.commit()
    return results
