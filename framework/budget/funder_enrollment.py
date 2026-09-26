"""Initialize saved tenant funding in the existing financial reconciliation lane."""

from config import settings as config
from framework.budget.deployment_activation import inspect_tenant_activation, retire_rejected_activation_deliveries
from framework.budget.funder_authority import FunderRedisAuthority
from framework.budget.funder_cutover import cutover_funder
from framework.budget.funder_delivery import SessionFactory, bounded_session, require_tenant
from framework.budget.funder_rebuild import RebuildPending
from framework.budget.funder_reconciliation import RECONCILIATION_ACTOR
from framework.budget.funder_runtime import claim_funding_provider
from framework.budget.policy_store import (
    BudgetPolicyNotProvisionedError,
    ensure_budget_policy_in_session,
    get_active_budget_policy_in_session,
    registered_budget_policy_default,
)
from framework.database.connection import get_current_tenant
from framework.extensions.budget_context import resolve_budget_primary_context
from framework.plugins.contracts import AuthPrincipal
from framework.plugins.registry import DEFAULT_PROVIDER_ID


async def reconcile_missing_tenant_budget(sessions: SessionFactory, authority: FunderRedisAuthority) -> str:
    """Use the composition's primary context and saved policy, never reporting.

    An existing authority belongs to normal reconciliation, including interrupted
    enrollment. No provider call, policy creation, cap reset or outbox replay is
    performed here. Proven rejected receipts are archived before inspection.
    One rebuild page bounds the first run; later runs resume it.
    """
    tenant = get_current_tenant()
    require_tenant(tenant)
    assert tenant is not None
    context = await resolve_budget_primary_context(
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
    async with bounded_session(sessions) as session:
        try:
            await get_active_budget_policy_in_session(session, policy_id=context.policy_template_id)
        except BudgetPolicyNotProvisionedError:
            # Provision the composition's registered initial policy, as the admin
            # endpoints do; otherwise an extension-funded tenant can never enroll.
            await ensure_budget_policy_in_session(
                session,
                policy_id=context.policy_template_id,
                default_document=registered_budget_policy_default(context.policy_template_id),
            )
            await session.commit()
    await retire_rejected_activation_deliveries(sessions, context=context)
    fence, inventory = await inspect_tenant_activation(
        sessions, environment=config.settings.ENVIRONMENT, context=context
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
            or (context.override_path[-1] if context.override_path else None),
        )
    except RebuildPending:
        return "checkpointed"
    return "initialized"
