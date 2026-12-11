"""Enroll funding pools from saved policy and immutable financial opening evidence."""

from collections.abc import Mapping
from datetime import date
from typing import Any

import sqlalchemy as sa

from config.settings import settings as config
from framework.billing.canonical_json import canonical_json_digest
from framework.budget import funder_rebuild
from framework.budget.context import BudgetContext, BudgetSubject
from framework.budget.contributed_context import (
    resolve_budget_primary_context,
    resolve_scoped_budget_funding,
    snapshot_budget_policy_defaults,
)
from framework.budget.deployment_activation import inspect_tenant_activation
from framework.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderRedisAuthority
from framework.budget.funder_delivery import SessionFactory, bounded_session, fence_from_row, require_tenant
from framework.budget.funder_opening import opening_settled_in_session
from framework.budget.funder_rebuild import RebuildPending, _operator_text, require_recovery_role
from framework.budget.funder_reconciliation import RECONCILIATION_ACTOR
from framework.budget.funder_runtime import claim_funding_provider
from framework.budget.identity import (
    TenantShardIdentity,
    canonical_budget_subject_key,
    canonical_budget_subject_key_for,
)
from framework.budget.policy import require_single_funder_policy
from framework.budget.policy_initialization import initialize_budget_policies_in_session
from framework.budget.policy_store import get_active_budget_policy_in_session
from framework.database.connection import get_current_tenant
from framework.extensions.loader import load_configured_extensions
from framework.plugins.contracts import AuthPrincipal, ScopeRef
from framework.plugins.registry import DEFAULT_PROVIDER_ID
from framework.services.scoped_config_override_service import ScopedConfigOverrideService


async def enroll_funder(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    fence: FunderFence,
    *,
    context: BudgetContext,
    actor: str,
    reason: str,
    max_pages: int = 100,
    include_unscoped: bool = False,
    expected_cap_owner_digest: str | None = None,
) -> FunderFence:
    """Enroll a verified funding pool from immutable opening charges and bound attempts.

    SQL locks close the first-authority insertion race with late opening receipts
    and adjustments. Redis publication runs only after this transaction commits.
    """

    policy_template_id = context.policy_template_id
    has_cap_override = context.allowance_override_usd is not None
    cap_scope = context.allowance_override_scope or (
        context.override_path[-1] if context.override_path and context.funder_subject.subject_type != "tenant" else None
    )
    unscoped_provider = context.provider if include_unscoped else None
    if fence.subject_key != canonical_budget_subject_key(context):
        raise AuthorityUnavailable("Enrollment context does not own the funding subject")
    _operator_text(actor)
    _operator_text(reason)
    _operator_text(policy_template_id)
    if has_cap_override and cap_scope is None:
        raise AuthorityUnavailable("Scoped enrollment requires the exact cap-owning scope")
    tenant = get_current_tenant()
    require_tenant(tenant)
    assert tenant is not None
    _require_enrollment_tenant_identity(
        fence, tenant=tenant, include_unscoped=include_unscoped, unscoped_provider=unscoped_provider
    )
    async with bounded_session(sessions) as session:
        await require_recovery_role(session)
        if cap_scope is not None:
            await _require_scoped_cap_definition(
                session,
                fence,
                cap_scope=cap_scope,
                policy_template_id=policy_template_id,
                has_cap_override=has_cap_override,
                expected_cap_owner_digest=expected_cap_owner_digest,
            )
        # Serialize enrollment with the policy editor's head lock. Otherwise an
        # editor can finish its authority fanout before this new row exists,
        # leaving a newly opened funder on an obsolete cap indefinitely.

        locked_policy = await session.scalar(
            sa.text("SELECT policy_id FROM budget_policy_active WHERE policy_id=:policy FOR UPDATE"),
            {"policy": policy_template_id},
        )
        if locked_policy is None:
            raise AuthorityUnavailable("Enrollment requires a provisioned budget policy")
        policy = await get_active_budget_policy_in_session(session, policy_id=policy_template_id)

        try:
            require_single_funder_policy(policy.document)
        except ValueError as exc:
            raise AuthorityUnavailable(str(exc)) from exc
        if not has_cap_override and policy.document.monthly_cap_usd != fence.cap_usd:
            raise AuthorityUnavailable("Enrollment cap does not match the current budget policy")
        await session.execute(sa.text("LOCK TABLE llm_usage_events, llm_usage_adjustments IN SHARE ROW EXCLUSIVE MODE"))
        existing = await _lock_existing_authority(session, fence, tenant=tenant)
        if existing is not None:
            current = _require_matching_enrollment(
                existing,
                fence,
                include_unscoped=include_unscoped,
                policy_template_id=policy_template_id,
                has_cap_override=has_cap_override,
                cap_scope=cap_scope,
                unscoped_provider=unscoped_provider,
            )
            await session.commit()
            return current
        if fence.policy_digest != policy.digest:
            raise AuthorityUnavailable("Enrollment policy changed after inspection")
        pending = await session.scalar(
            sa.text("""
            SELECT EXISTS(SELECT 1 FROM persistence_outbox
                LEFT JOIN persistence_outbox_llm_usage llm_usage ON llm_usage.outbox_id = persistence_outbox.id
                WHERE handler='record_llm_usage'
                AND (usage_budget_subject_key=:subject OR (:unscoped AND usage_budget_subject_key IS NULL)))
        """),
            {"subject": fence.subject_key, "unscoped": include_unscoped},
        )
        if pending:
            raise AuthorityUnavailable("Pending accounting must be reconciled before enrollment; no outbox was drained")
        # Read the immutable opening projection while receipt insertion is fenced.
        await opening_settled_in_session(
            session,
            tenant=tenant,
            subject=fence.subject_key,
            period=fence.period_start,
            include_unscoped=include_unscoped,
        )
        await claim_funding_provider(session, tenant=tenant, context=context, explicit=False)
        await _insert_rebuilding_authority(
            session,
            fence,
            tenant=tenant,
            include_unscoped=include_unscoped,
            policy_template_id=policy_template_id,
            has_cap_override=has_cap_override,
            cap_scope=cap_scope,
            unscoped_provider=unscoped_provider,
        )
        await session.commit()
    return await funder_rebuild.rebuild_funder(
        sessions, authority, fence, actor=actor, reason=reason, initial=True, max_pages=max_pages
    )


def _require_enrollment_tenant_identity(
    fence: FunderFence, *, tenant: str, include_unscoped: bool, unscoped_provider: str | None
) -> None:
    if include_unscoped and (
        unscoped_provider is None
        or fence.subject_key
        != canonical_budget_subject_key_for(
            BudgetSubject(provider=unscoped_provider, subjectType="tenant", subjectId=tenant),
            context_provider=unscoped_provider,
        )
    ):
        raise AuthorityUnavailable("Unscoped historical charges can only fund the verified tenant subject")
    if fence.shard != TenantShardIdentity.from_tenant_database(
        environment=fence.shard.environment, tenant_database=tenant
    ):
        raise AuthorityUnavailable("Enrollment shard does not match the active tenant database")


async def _require_scoped_cap_definition(
    session: Any,
    fence: FunderFence,
    *,
    cap_scope: ScopeRef,
    policy_template_id: str,
    has_cap_override: bool,
    expected_cap_owner_digest: str | None,
) -> None:
    """Lock the cap-owning scope and prove the manifest still matches its funding definition."""
    # Same scope -> policy -> authority lock order as a scoped edit.
    await ScopedConfigOverrideService._lock(session, cap_scope.provider, cap_scope.scope_type, cap_scope.scope_id)
    document = await session.scalar(
        sa.text("""SELECT override_document FROM scoped_config_overrides
                    WHERE provider=:provider AND scope_type=:type AND scope_id=:id"""),
        {"provider": cap_scope.provider, "type": cap_scope.scope_type, "id": cap_scope.scope_id},
    )
    if expected_cap_owner_digest is not None and (
        document is None or canonical_json_digest(document) != expected_cap_owner_digest
    ):
        raise AuthorityUnavailable("Enrollment cap owner changed after inspection")
    definition = resolve_scoped_budget_funding(scope=cap_scope, document=(document or {}).get("budget") or {})
    subjects = {
        canonical_budget_subject_key_for(subject, context_provider=cap_scope.provider)
        for subject in definition.subjects
    }
    if (
        fence.subject_key not in subjects
        or definition.policy_template_id != policy_template_id
        or (definition.allowance_override_usd is not None) != has_cap_override
        or (has_cap_override and definition.allowance_override_usd != fence.cap_usd)
    ):
        raise AuthorityUnavailable("Enrollment manifest does not match the current scoped funding definition")


async def _lock_existing_authority(session: Any, fence: FunderFence, *, tenant: str) -> Mapping[str, Any] | None:
    return (
        (
            await session.execute(
                sa.text("""
            SELECT * FROM funder_authorities WHERE tenant_name=:tenant AND subject_key=:subject
                AND period_start=:period FOR UPDATE
        """),
                {"tenant": tenant, "subject": fence.subject_key, "period": fence.period_start},
            )
        )
        .mappings()
        .one_or_none()
    )


def _require_matching_enrollment(
    existing: Mapping[str, Any],
    fence: FunderFence,
    *,
    include_unscoped: bool,
    policy_template_id: str,
    has_cap_override: bool,
    cap_scope: ScopeRef | None,
    unscoped_provider: str | None,
) -> FunderFence:
    """Return the existing active authority when its enrollment contract and policy match this one."""
    if (
        existing["include_unscoped"] != include_unscoped
        or existing["policy_template_id"] != policy_template_id
        or existing["has_cap_override"] != has_cap_override
        or existing["cap_scope_provider"] != (cap_scope.provider if cap_scope else None)
        or existing["cap_scope_type"] != (cap_scope.scope_type if cap_scope else None)
        or existing["cap_scope_id"] != (cap_scope.scope_id if cap_scope else None)
        or existing["unscoped_provider"] != unscoped_provider
    ):
        raise AuthorityUnavailable("Existing authority has a different enrollment contract")
    current = fence_from_row(existing)
    if current.cap_usd != fence.cap_usd or current.policy_digest != fence.policy_digest:
        raise AuthorityUnavailable("Enrollment cannot overwrite the current policy")
    if existing["status"] != "active":
        raise AuthorityUnavailable("Enrollment is retained but incomplete; resume its recorded recovery run")
    return current


async def _insert_rebuilding_authority(
    session: Any,
    fence: FunderFence,
    *,
    tenant: str,
    include_unscoped: bool,
    policy_template_id: str,
    has_cap_override: bool,
    cap_scope: ScopeRef | None,
    unscoped_provider: str | None,
) -> None:
    await session.execute(
        sa.text("""
            INSERT INTO funder_authorities(subject_key,period_start,tenant_name,environment,shard_key,
                generation,policy_digest,cap_usd,status,include_unscoped,
                policy_template_id,has_cap_override,cap_scope_provider,cap_scope_type,cap_scope_id,unscoped_provider)
            VALUES(:subject,:period,:tenant,:environment,:shard,:generation,:policy,:cap,'rebuilding',:unscoped,
                :template,:override,:scope_provider,:scope_type,:scope_id,:unscoped_provider)
        """),
        {
            "subject": fence.subject_key,
            "period": fence.period_start,
            "tenant": tenant,
            "environment": fence.shard.environment,
            "shard": fence.shard.tenant_shard_key,
            "generation": fence.generation,
            "policy": fence.policy_digest,
            "cap": fence.cap_usd,
            "unscoped": include_unscoped,
            "template": policy_template_id,
            "override": has_cap_override,
            "scope_provider": cap_scope.provider if cap_scope else None,
            "scope_type": cap_scope.scope_type if cap_scope else None,
            "scope_id": cap_scope.scope_id if cap_scope else None,
            "unscoped_provider": unscoped_provider,
        },
    )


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
    fence, inventory = await inspect_tenant_activation(
        sessions, environment=config.ENVIRONMENT, context=context, period_start=period_start
    )
    if inventory["status"] != "not_enrolled":
        return "existing"
    try:
        await enroll_funder(
            sessions,
            authority,
            fence,
            actor=RECONCILIATION_ACTOR,
            reason="Reconcile missing enforcement from saved policy and durable historical charges",
            max_pages=1,
            include_unscoped=context.funder_subject.subject_type == "tenant",
            context=context,
        )
    except RebuildPending:
        return "checkpointed"
    return "initialized"
