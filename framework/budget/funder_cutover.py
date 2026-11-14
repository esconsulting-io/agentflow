"""Explicit historical cutover; ledger truth is never repriced or rewritten."""

from decimal import Decimal
from typing import Any

import sqlalchemy as sa

from framework.budget.context import BudgetSubject
from framework.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderRedisAuthority, usd_units
from framework.budget.funder_delivery import SessionFactory, bounded_session, fence_from_row, require_tenant
from framework.budget.identity import TenantShardIdentity, canonical_budget_subject_key_for
from framework.budget.policy import exact_usd
from framework.database.connection import get_current_tenant
from framework.logging.enhanced_logger import get_logger
from framework.plugins.contracts import ScopeRef


async def legacy_snapshot_in_session(
    session: Any, *, tenant: str, subject: str, period: Any, include_unscoped: bool
) -> dict[str, Any]:
    """Called under the authority row lock; mutation triggers serialize with it.

    Only unenrolled history is included. New enrolled attempts remain entirely
    in the existing delivery/rebuild protocol. Migration 0231 records the fixed
    cohort whose historical unknown exposure was explicitly accepted. All other
    unresolved calls still fail closed unless a privileged operator has recorded
    a positive hold or an explicit unreserved exclusion. Recorded charges are never excluded.
    """
    params = {"tenant": tenant, "subject": subject, "period": period, "unscoped": include_unscoped}
    unresolved = (
        (
            await session.execute(
                sa.text("""
        SELECT p.attempt_id,p.phase FROM provider_attempt_evidence p
            LEFT JOIN funder_attempt_bindings b ON b.attempt_id=p.attempt_id
            LEFT JOIN llm_usage_events u ON u.provider_attempt_id=p.attempt_id
            WHERE p.tenant_name=:tenant
                AND (p.budget_subject_key=:subject OR (:unscoped AND p.budget_subject_key IS NULL))
                AND coalesce(p.budget_period_start,date_trunc('month',p.created_at AT TIME ZONE 'UTC')::date)=:period
                AND b.attempt_id IS NULL
                AND NOT EXISTS(SELECT 1 FROM legacy_attempt_cutoff c WHERE c.attempt_id=p.attempt_id)
                AND NOT EXISTS(SELECT 1 FROM historical_exposure_holds h WHERE h.attempt_id=p.attempt_id
                    AND h.tenant_name=:tenant AND h.subject_key=:subject AND h.period_start=:period
                    AND h.evidence_digest=p.evidence_digest)
                AND NOT EXISTS(SELECT 1 FROM historical_exposure_exclusions x WHERE x.attempt_id=p.attempt_id
                    AND x.tenant_name=:tenant AND x.subject_key=:subject AND x.period_start=:period
                    AND x.evidence_digest=p.evidence_digest)
                AND (p.phase IN ('dispatchable','unknown') OR
                     (p.phase='settled' AND u.provider_attempt_id IS NULL))
            ORDER BY p.attempt_id LIMIT 21
    """),
                params,
            )
        )
        .mappings()
        .all()
    )
    if unresolved:
        get_logger().warning(
            "Historical provider outcomes require explicit resolution",
            event="historical_provider_outcomes_unresolved",
            data={
                "tenant": tenant,
                "subject": subject,
                "period": period.isoformat(),
                "attempt_ids": [str(row["attempt_id"]) for row in unresolved[:20]],
                "sample_truncated": len(unresolved) > 20,
            },
        )
        raise AuthorityUnavailable("Historical provider outcomes remain unresolved; cutover retains the hard stop")
    row = (
        (
            await session.execute(
                sa.text("""
        SELECT count(*) AS legacy_event_count,
            coalesce(sum(u.total_cost_usd+coalesce(c.adjustment,0)),0) AS legacy_settled_usd
        FROM llm_usage_events u
        LEFT JOIN LATERAL (SELECT sum(amount_usd) AS adjustment FROM llm_usage_adjustments
            WHERE usage_event_id=u.id) c ON true
        WHERE u.tenant_name=:tenant
            AND (u.budget_subject_key=:subject OR (:unscoped AND u.budget_subject_key IS NULL))
            AND coalesce(u.budget_period_start,date_trunc('month',u.created_at AT TIME ZONE 'UTC')::date)=:period
            AND NOT EXISTS(SELECT 1 FROM funder_attempt_bindings b WHERE b.attempt_id=u.provider_attempt_id)
    """),
                params,
            )
        )
        .mappings()
        .one()
    )
    holds = (
        (
            await session.execute(
                sa.text("""
        SELECT coalesce(sum(h.exposure_usd),0) AS legacy_reserved_usd, count(*) AS legacy_active_attempts
        FROM historical_exposure_holds h JOIN provider_attempt_evidence p USING(attempt_id)
        WHERE h.tenant_name=:tenant AND h.subject_key=:subject AND h.period_start=:period
            AND h.evidence_digest=p.evidence_digest
            AND (p.phase IN ('dispatchable','unknown') OR (p.phase='settled' AND NOT EXISTS(
                SELECT 1 FROM llm_usage_events u WHERE u.provider_attempt_id=p.attempt_id)))
    """),
                params,
            )
        )
        .mappings()
        .one()
    )
    snapshot = {**dict(row), **dict(holds)}
    # Only the budget checkpoint uses counter precision; historical receipts
    # remain unchanged, including after a later signed correction and rebuild.
    snapshot["legacy_settled_usd"] = exact_usd(Decimal(row["legacy_settled_usd"]))
    usd_units(snapshot["legacy_settled_usd"] + snapshot["legacy_reserved_usd"])
    if snapshot["legacy_active_attempts"] > 10000:
        raise AuthorityUnavailable("Historical exposure exceeds the active-attempt limit")
    return snapshot


async def cutover_funder(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    fence: FunderFence,
    *,
    actor: str,
    reason: str,
    writers_quiesced: bool,
    allow_live_legacy_writers: bool = False,
    include_unscoped: bool = False,
    unscoped_provider: str | None = None,
    policy_template_id: str = "default",
    has_cap_override: bool = False,
    cap_scope: ScopeRef | None = None,
    reconcile_missing: bool = False,
    max_pages: int = 100,
    expected_cap_owner_digest: str | None = None,
) -> FunderFence:
    """Provision one reviewed funder/month without discarding accounting.

    The operator must stop old application writers and verify their pending
    accounting before invoking this command, unless explicitly accepting live
    legacy-writer risk in development. The financial reconciliation lane may
    enroll missing state behind admission's closed gate instead. A bounded table lock closes the
    registry-insertion race; normal requests never acquire it. No outbox is
    drained and no Redis key or historical record is deleted.
    """
    from framework.budget.funder_rebuild import _operator_text, rebuild_funder, require_recovery_role

    if allow_live_legacy_writers and fence.shard.environment not in {"dev", "development", "local", "test"}:
        raise AuthorityUnavailable("Live legacy-writer cutover is restricted to development environments")
    if writers_quiesced is not True and allow_live_legacy_writers is not True and not reconcile_missing:
        raise AuthorityUnavailable("Cutover requires explicit confirmation that legacy paid writers are quiesced")
    # Reconciliation runs behind admission's missing-authority denial. The same
    # table locks, unresolved-accounting checks and legacy-write fencing below
    # close enrollment races; it does not assert that deployment stopped writers.
    # Recovery-role authorization still applies, including to this entry point.
    _operator_text(actor)
    _operator_text(reason)
    _operator_text(policy_template_id)
    if has_cap_override and cap_scope is None:
        raise AuthorityUnavailable("Scoped cutover requires the exact cap-owning scope")
    tenant = get_current_tenant()
    require_tenant(tenant)
    assert tenant is not None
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
        raise AuthorityUnavailable("Cutover shard does not match the active tenant database")
    async with bounded_session(sessions) as session:
        await require_recovery_role(session)
        if cap_scope is not None:
            from framework.budget.contributed_context import resolve_scoped_budget_funding
            from framework.services.scoped_config_override_service import ScopedConfigOverrideService

            # Same scope -> policy -> authority lock order as a scoped edit.
            await ScopedConfigOverrideService._lock(
                session, cap_scope.provider, cap_scope.scope_type, cap_scope.scope_id
            )
            document = await session.scalar(
                sa.text("""SELECT override_document FROM scoped_config_overrides
                    WHERE provider=:provider AND scope_type=:type AND scope_id=:id"""),
                {"provider": cap_scope.provider, "type": cap_scope.scope_type, "id": cap_scope.scope_id},
            )
            if expected_cap_owner_digest is not None:
                from framework.billing.canonical_json import canonical_json_digest

                if document is None or canonical_json_digest(document) != expected_cap_owner_digest:
                    raise AuthorityUnavailable("Cutover cap owner changed after inspection")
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
                raise AuthorityUnavailable("Cutover manifest does not match the current scoped funding definition")
        # Serialize enrollment with the policy editor's head lock. Otherwise an
        # editor can finish its authority fanout before this new row exists,
        # leaving a newly opened funder on an obsolete cap indefinitely.
        from framework.budget.policy_store import get_active_budget_policy_in_session

        locked_policy = await session.scalar(
            sa.text("SELECT policy_id FROM budget_policy_active WHERE policy_id=:policy FOR UPDATE"),
            {"policy": policy_template_id},
        )
        if locked_policy is None:
            raise AuthorityUnavailable("Cutover requires a provisioned budget policy")
        policy = await get_active_budget_policy_in_session(session, policy_id=policy_template_id)
        from framework.budget.policy import require_single_funder_policy

        try:
            require_single_funder_policy(policy.document)
        except ValueError as exc:
            raise AuthorityUnavailable(str(exc)) from exc
        if not has_cap_override and policy.document.monthly_cap_usd != fence.cap_usd:
            raise AuthorityUnavailable("Cutover cap does not match the current budget policy")
        await session.execute(
            sa.text(
                "LOCK TABLE llm_usage_events, llm_usage_adjustments, "
                "provider_attempt_evidence IN SHARE ROW EXCLUSIVE MODE"
            )
        )
        existing = (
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
        if existing is not None:
            if (
                not existing["track_legacy"]
                or existing["include_unscoped"] != include_unscoped
                or existing["policy_template_id"] != policy_template_id
                or existing["has_cap_override"] != has_cap_override
                or existing["cap_scope_provider"] != (cap_scope.provider if cap_scope else None)
                or existing["cap_scope_type"] != (cap_scope.scope_type if cap_scope else None)
                or existing["cap_scope_id"] != (cap_scope.scope_id if cap_scope else None)
                or existing["unscoped_provider"] != unscoped_provider
            ):
                raise AuthorityUnavailable("Existing authority has a different cutover contract")
            current = fence_from_row(existing)
            if current.cap_usd != fence.cap_usd or current.policy_digest != fence.policy_digest:
                raise AuthorityUnavailable("Cutover cannot overwrite the current policy")
            if existing["status"] != "active":
                raise AuthorityUnavailable("Cutover is retained but incomplete; resume its recorded recovery run")
            await session.commit()
            return current
        pending = await session.scalar(
            sa.text("""
            SELECT EXISTS(SELECT 1 FROM persistence_outbox WHERE handler='record_llm_usage'
                AND (usage_budget_subject_key=:subject OR (:unscoped AND usage_budget_subject_key IS NULL)))
        """),
            {"subject": fence.subject_key, "unscoped": include_unscoped},
        )
        if pending:
            raise AuthorityUnavailable("Pending accounting must be reconciled before cutover; no outbox was drained")
        # Validate unknown exposure before provisioning, while writers are fenced.
        await legacy_snapshot_in_session(
            session,
            tenant=tenant,
            subject=fence.subject_key,
            period=fence.period_start,
            include_unscoped=include_unscoped,
        )
        await session.execute(
            sa.text("""
            INSERT INTO funder_authorities(subject_key,period_start,tenant_name,environment,shard_key,
                generation,policy_digest,cap_usd,status,track_legacy,include_unscoped,legacy_dirty,
                policy_template_id,has_cap_override,cap_scope_provider,cap_scope_type,cap_scope_id,unscoped_provider)
            VALUES(:subject,:period,:tenant,:environment,:shard,:generation,:policy,:cap,'rebuilding',true,:unscoped,true,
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
        await session.commit()
    return await rebuild_funder(
        sessions, authority, fence, actor=actor, reason=reason, initial=True, max_pages=max_pages
    )
