"""Initialize saved tenant funding in the existing financial reconciliation lane."""

from datetime import date

from config import settings as config
from framework.budget.context import BudgetContext
from framework.budget.contributed_context import resolve_budget_primary_context, snapshot_budget_policy_defaults
from framework.budget.deployment_activation import inspect_tenant_activation, retire_rejected_activation_deliveries
from framework.budget.funder_authority import FunderRedisAuthority
from framework.budget.funder_cutover import cutover_funder
from framework.budget.funder_delivery import SessionFactory, bounded_session, require_tenant
from framework.budget.funder_rebuild import RebuildPending
from framework.budget.funder_reconciliation import RECONCILIATION_ACTOR
from framework.budget.funder_runtime import claim_funding_provider
from framework.budget.policy_initialization import initialize_budget_policies_in_session
from framework.database.connection import get_current_tenant
from framework.extensions.loader import load_configured_extensions
from framework.plugins.contracts import AuthPrincipal
from framework.plugins.registry import DEFAULT_PROVIDER_ID


async def resolve_tenant_budget_context() -> BudgetContext:
    """Resolve the financial worker's primary context in the active tenant."""
    tenant = get_current_tenant()
    require_tenant(tenant)
    assert tenant is not None
    return await resolve_budget_primary_context(
        principal=AuthPrincipal(
            provider=DEFAULT_PROVIDER_ID,
            issuer="agentflow-financial-worker",
            subject=RECONCILIATION_ACTOR,
            principal_type="service",
            tenant_name=tenant,
        ),
        tenant_name=tenant,
        scope_path=None,
    )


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


async def reconcile_missing_funder(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    *,
    context: BudgetContext,
    period_start: date | None = None,
) -> str:
    """Share tenant enrollment's evidence fences with a verified scoped context."""
    tenant = get_current_tenant()
    require_tenant(tenant)
    assert tenant is not None
    await retire_rejected_activation_deliveries(sessions, context=context)
    fence, inventory = await inspect_tenant_activation(
        sessions, environment=config.settings.ENVIRONMENT, context=context, period_start=period_start
    )
    if inventory["status"] != "not_enrolled":
        return "existing"
    async with bounded_session(sessions) as session:
        await claim_funding_provider(session, tenant=tenant, context=context, explicit=False)
        await session.commit()
    try:
        await cutover_funder(
            sessions,
            authority,
            fence,
            actor=RECONCILIATION_ACTOR,
            reason="Reconcile missing enforcement from saved policy and durable historical charges",
            writers_quiesced=False,
            reconcile_missing=True,
            max_pages=1,
            include_unscoped=context.funder_subject.subject_type == "tenant",
            unscoped_provider=context.provider if context.funder_subject.subject_type == "tenant" else None,
            policy_template_id=context.policy_template_id,
            has_cap_override=context.allowance_override_usd is not None,
            cap_scope=context.allowance_override_scope
            or (
                context.override_path[-1]
                if context.override_path and context.funder_subject.subject_type != "tenant"
                else None
            ),
        )
    except RebuildPending:
        return "checkpointed"
    return "initialized"
