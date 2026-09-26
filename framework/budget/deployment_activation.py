"""Deployment-owned funding enrollment, never a request/startup fallback.

Writers must be stopped unless the caller explicitly accepts live legacy-writer
risk in development. Existing authorities and historical prices are preserved.
"""

from datetime import date, datetime, timezone
import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.billing.rejected_admission_usage import archive_rejected_admission_usage
from framework.budget.context import BudgetContext
from framework.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderRedisAuthority
from framework.budget.funder_cutover import cutover_funder, legacy_snapshot_in_session
from framework.budget.funder_delivery import SessionFactory, bounded_session, fence_from_row, require_tenant
from framework.budget.funder_rebuild import rebuild_funder, require_recovery_role
from framework.budget.funder_runtime import claim_funding_provider
from framework.budget.identity import BudgetPeriod, TenantShardIdentity, canonical_budget_subject_key
from framework.budget.policy import require_single_funder_policy
from framework.budget.policy_store import get_active_budget_policy_in_session
from framework.budget.providers import tenant_budget_context
from framework.database.connection import get_current_tenant
from framework.logging.enhanced_logger import get_logger


async def retire_rejected_activation_deliveries(sessions: SessionFactory, *, context: BudgetContext) -> int:
    """Retire at most 50 proven non-dispatch receipts, never replay pending usage.

    Deployment and periodic enrollment share this recovery step. The inspector
    stays read-only. Queue locks serialize with outbox workers; the existing
    archive helper locks/rechecks retained attempt evidence. Archive and queue
    acknowledgement commit together. Malformed, charged, or ambiguous receipts
    remain pending and continue to block enrollment.
    """
    tenant = get_current_tenant()
    require_tenant(tenant)
    retired = 0
    async with bounded_session(sessions) as session:
        await require_recovery_role(session)
        rows = (
            (
                await session.execute(
                    sa.text("""
                    SELECT o.id, o.payload FROM persistence_outbox o
                    JOIN provider_attempt_evidence a
                      ON a.usage_event_key=o.payload->>'usage_event_key' AND a.tenant_name=:tenant
                    WHERE o.handler='record_llm_usage' AND a.phase='rejected'
                      AND (o.usage_budget_subject_key=:subject
                           OR (:unscoped AND o.usage_budget_subject_key IS NULL))
                      AND NOT EXISTS (SELECT 1 FROM llm_usage_events u
                                      WHERE u.usage_event_key=a.usage_event_key)
                    ORDER BY o.id LIMIT 50 FOR UPDATE OF o SKIP LOCKED
                """),
                    {
                        "tenant": tenant,
                        "subject": canonical_budget_subject_key(context),
                        "unscoped": context.funder_subject.subject_type == "tenant",
                    },
                )
            )
            .mappings()
            .all()
        )
        for row in rows:
            try:
                event = LlmUsageOutboxPayload.decode(row["payload"])
            except (TypeError, ValueError):
                continue
            if event.tenant_name != tenant:
                continue
            if await archive_rejected_admission_usage(session, event, row["payload"]):
                await session.execute(sa.text("DELETE FROM persistence_outbox WHERE id=:id"), {"id": row["id"]})
                retired += 1
        await session.commit()
    if retired:
        get_logger().info(
            "Proven non-dispatch receipts archived and acknowledged before budget enrollment",
            event="budget.enrollment.rejected_deliveries_retired",
            data={"tenant_name": tenant, "retired_records": retired},
        )
    return retired


async def pending_usage_diagnostics(
    session: AsyncSession, *, subject: str, include_unscoped: bool
) -> dict[str, int | bool]:
    """Count shapes in an unordered bounded sample, never return payloads or IDs.

    Uses the enrollment guard's exact scope predicate. Counts overlap and are
    diagnostic only, not evidence that a record is safe to discard.
    """
    rows = (
        (
            await session.execute(
                sa.text("""
        SELECT jsonb_typeof(payload) = 'object' AS is_object,
            (NOT (payload ? 'accounting_contract_version')
                OR payload->'accounting_contract_version' = '0'::jsonb) AS legacy,
            payload->'accounting_contract_version' = '1'::jsonb AS current_contract,
            payload ? 'provider_attempt_id' AS attempt_id_field,
            payload ?| ARRAY['charge_digest', 'billable_line_items', 'charge_source',
                'charge_currency', 'charge_source_reference'] AS charge_evidence_field,
            attempts > 0 AS retrying,
            next_retry_at = 'infinity'::timestamptz AS parked
        FROM persistence_outbox WHERE handler='record_llm_usage'
            AND (usage_budget_subject_key=:subject
                OR (:unscoped AND usage_budget_subject_key IS NULL))
        LIMIT 51
    """),
                {"subject": subject, "unscoped": include_unscoped},
            )
        )
        .mappings()
        .all()
    )
    sample = rows[:50]
    return {
        "sampled_records": len(sample),
        "has_more": len(rows) > 50,
        "legacy_contract_records": sum(bool(r["is_object"] and r["legacy"]) for r in sample),
        "current_contract_records": sum(bool(r["is_object"] and r["current_contract"]) for r in sample),
        "other_contract_records": sum(
            bool(r["is_object"] and not r["legacy"] and not r["current_contract"]) for r in sample
        ),
        "non_object_records": sum(not r["is_object"] for r in sample),
        "attempt_id_field_records": sum(bool(r["is_object"] and r["attempt_id_field"]) for r in sample),
        "charge_evidence_field_records": sum(bool(r["is_object"] and r["charge_evidence_field"]) for r in sample),
        "retrying_records": sum(bool(r["retrying"]) for r in sample),
        "parked_records": sum(bool(r["parked"]) for r in sample),
    }


async def provision_deployment_recovery_role(sessions: SessionFactory) -> None:
    """Provision only the deployment database principal, using its existing DDL privileges.

    This is never called by web startup or a request. An unprivileged deployment
    fails explicitly; it cannot grant itself privilege or weaken recovery checks.
    """
    async with bounded_session(sessions) as session:
        await session.execute(sa.text("SELECT pg_advisory_xact_lock(hashtext('agentflow_budget_recovery'))"))
        await session.execute(
            sa.text("""
            DO $role$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='agentflow_budget_recovery') THEN
                    CREATE ROLE agentflow_budget_recovery NOLOGIN;
                END IF;
                IF NOT pg_has_role(session_user, 'agentflow_budget_recovery', 'MEMBER') THEN
                    EXECUTE format('GRANT agentflow_budget_recovery TO %I', session_user);
                END IF;
            END $role$;
        """)
        )
        await require_recovery_role(session)
        await session.commit()


async def inspect_tenant_activation(
    sessions: SessionFactory,
    *,
    environment: str,
    context: BudgetContext | None = None,
    period_start: date | None = None,
) -> tuple[FunderFence, dict]:
    """Read-only preflight, including actual history and unresolved accounting.

    One tenant at a time; no provider/catalog lookup or reporting dependency.
    Apply repeats the checks under the existing cutover locks.
    """
    tenant = get_current_tenant()
    require_tenant(tenant)
    assert tenant is not None
    context = context if context is not None else tenant_budget_context(tenant)
    include_unscoped = context.funder_subject.subject_type == "tenant"
    cap_scope = context.allowance_override_scope or (
        context.override_path[-1] if context.override_path and not include_unscoped else None
    )
    subject = canonical_budget_subject_key(context)
    period = (
        period_start if period_start is not None else BudgetPeriod.from_instant(datetime.now(timezone.utc)).period_start
    )
    if period.day != 1:
        raise ValueError("Budget enrollment period must start on the first of the month")
    shard = TenantShardIdentity.from_tenant_database(environment=environment, tenant_database=tenant)
    async with bounded_session(sessions) as session:
        await require_recovery_role(session)
        policy = await get_active_budget_policy_in_session(session, policy_id=context.policy_template_id)
        require_single_funder_policy(policy.document)
        cap = (
            context.allowance_override_usd
            if context.allowance_override_usd is not None
            else policy.document.monthly_cap_usd
        )
        mismatch = await session.scalar(
            sa.text("""SELECT 1 FROM funder_authorities WHERE tenant_name=:tenant AND status<>'retired'
                AND (environment<>:environment OR shard_key<>:shard) LIMIT 1"""),
            {"tenant": tenant, "environment": environment, "shard": shard.tenant_shard_key},
        )
        if mismatch:
            raise AuthorityUnavailable("Deployment budget inventory belongs to a different runtime shard")
        row = (
            (
                await session.execute(
                    sa.text("""SELECT * FROM funder_authorities
                    WHERE tenant_name=:tenant AND subject_key=:subject AND period_start=:period"""),
                    {"tenant": tenant, "subject": subject, "period": period},
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is not None:
            fence = fence_from_row(row)
            if (
                row["status"] == "retired"
                or row["policy_template_id"] != context.policy_template_id
                or row["has_cap_override"] != (context.allowance_override_usd is not None)
                or row["cap_scope_provider"] != (cap_scope.provider if cap_scope else None)
                or row["cap_scope_type"] != (cap_scope.scope_type if cap_scope else None)
                or row["cap_scope_id"] != (cap_scope.scope_id if cap_scope else None)
                or fence.cap_usd != cap
            ):
                raise AuthorityUnavailable(
                    "Deployment cannot replace an existing tenant budget policy or retired authority"
                )
            # The authority digest is a dispatch fence, not the current policy
            # document checksum. Cap edits deliberately issue a fresh revision
            # (including A -> B -> A); other policy edits need not change it.
            # Validate the funding identity and effective cap above, then keep
            # the retained fence. Never reset a valid authority to policy.digest.
            return fence, {"status": row["status"], "epoch": row["epoch"], "lease_token": row["lease_token"]}
        pending = await pending_usage_diagnostics(session, subject=subject, include_unscoped=include_unscoped)
        if pending["sampled_records"]:
            get_logger().warning(
                "Pending usage records block budget enrollment",
                data={"event": "budget.enrollment.pending_usage", "tenant": tenant, **pending},
            )
            raise AuthorityUnavailable("Pending tenant accounting blocks activation; no outbox was drained")
        snapshot = await legacy_snapshot_in_session(
            session, tenant=tenant, subject=subject, period=period, include_unscoped=include_unscoped
        )
    return FunderFence(shard, subject, period, uuid.uuid4(), policy.digest, cap), {
        "status": "not_enrolled",
        **snapshot,
    }


async def activate_tenant_budget(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    *,
    environment: str,
    writers_quiesced: bool,
    actor: str,
    context: BudgetContext | None = None,
    allow_live_legacy_writers: bool = False,
) -> FunderFence:
    """Activate saved tenant policy and resume interrupted activation without reset."""
    if allow_live_legacy_writers and environment not in {"dev", "development", "local", "test"}:
        raise AuthorityUnavailable("Live legacy-writer cutover is restricted to development environments")
    if writers_quiesced is not True and allow_live_legacy_writers is not True:
        raise AuthorityUnavailable("Deployment activation requires stopped writers")
    tenant = get_current_tenant()
    require_tenant(tenant)
    assert tenant is not None
    context = context if context is not None else tenant_budget_context(tenant)
    async with bounded_session(sessions) as session:
        await claim_funding_provider(session, tenant=tenant, context=context, explicit=True)
        await session.commit()
    await retire_rejected_activation_deliveries(sessions, context=context)
    fence, inventory = await inspect_tenant_activation(sessions, environment=environment, context=context)
    if inventory["status"] == "not_enrolled":
        tenant = get_current_tenant()
        assert tenant is not None
        return await cutover_funder(
            sessions,
            authority,
            fence,
            actor=actor,
            reason=(
                "Deployment activation; live legacy-writer risk accepted for development"
                if allow_live_legacy_writers and not writers_quiesced
                else "Deployment activation of saved budget with stopped writers"
            ),
            writers_quiesced=writers_quiesced,
            allow_live_legacy_writers=allow_live_legacy_writers,
            include_unscoped=context.funder_subject.subject_type == "tenant",
            unscoped_provider=context.provider if context.funder_subject.subject_type == "tenant" else None,
            has_cap_override=context.allowance_override_usd is not None,
            cap_scope=context.allowance_override_scope
            or (
                context.override_path[-1]
                if context.override_path and context.funder_subject.subject_type != "tenant"
                else None
            ),
            policy_template_id=context.policy_template_id,
        )
    if inventory["status"] == "active":
        # A healthy existing budget is a true no-op, including its generation.
        try:
            await authority.read(fence)
        except AuthorityUnavailable:
            # PG may have committed before Redis OPEN. Resume the retained
            # checkpoint below; never reset its lease or accounting totals.
            pass
        else:
            return fence
    async with bounded_session(sessions) as session:
        run_id = await session.scalar(
            sa.text("""SELECT lease_token FROM funder_authorities
                WHERE tenant_name=:tenant AND subject_key=:subject AND period_start=:period
                    AND lease_until>clock_timestamp()+interval '5 seconds'"""),
            {"tenant": get_current_tenant(), "subject": fence.subject_key, "period": fence.period_start},
        )
    return await rebuild_funder(
        sessions,
        authority,
        fence,
        actor=actor,
        reason="Resume deployment tenant activation",
        initial=inventory["epoch"] == 0,
        resume_run_id=run_id,
    )
