"""Read-only funding enrollment inspection and bounded pending-accounting diagnostics."""

from datetime import date, datetime, timezone
import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.budget.active_policy import get_active_budget_policy_in_session
from agentflow_core.budget.funder_authority import AuthorityUnavailable, FunderFence
from agentflow_core.budget.funder_delivery import SessionFactory, bounded_session, fence_from_row, require_tenant
from agentflow_core.budget.funder_opening import opening_settled_in_session
from agentflow_core.budget.identity import BudgetPeriod, TenantShardIdentity, canonical_budget_subject_key
from agentflow_core.budget.policy import require_single_funder_policy
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.budget.recovery_role import require_recovery_role
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_context import BudgetContext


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
            payload->'accounting_contract_version' = '1'::jsonb AS current_contract,
            payload ? 'provider_attempt_id' AS attempt_id_field,
            payload ?| ARRAY['charge_digest', 'billable_line_items', 'charge_source',
                'charge_currency', 'charge_source_reference'] AS charge_evidence_field,
            attempts > 0 AS retrying,
            next_retry_at = 'infinity'::timestamptz AS parked
        FROM persistence_outbox
            LEFT JOIN persistence_outbox_llm_usage llm_usage ON llm_usage.outbox_id = persistence_outbox.id
        WHERE handler='record_llm_usage'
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
        "current_contract_records": sum(bool(r["is_object"] and r["current_contract"]) for r in sample),
        "invalid_contract_records": sum(bool(r["is_object"] and not r["current_contract"]) for r in sample),
        "non_object_records": sum(not r["is_object"] for r in sample),
        "attempt_id_field_records": sum(bool(r["is_object"] and r["attempt_id_field"]) for r in sample),
        "charge_evidence_field_records": sum(bool(r["is_object"] and r["charge_evidence_field"]) for r in sample),
        "retrying_records": sum(bool(r["retrying"]) for r in sample),
        "parked_records": sum(bool(r["parked"]) for r in sample),
    }


async def inspect_tenant_activation(
    sessions: SessionFactory,
    *,
    environment: str,
    context: BudgetContext | None = None,
    period_start: date | None = None,
) -> tuple[FunderFence, dict]:
    """Read-only preflight, including actual history and unresolved accounting.

    One tenant at a time; no provider/catalog lookup or reporting dependency.
    Enrollment repeats the checks under the opening-ledger locks.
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
            raise AuthorityUnavailable("Pending tenant accounting blocks enrollment; no outbox was drained")
        opening_settled = await opening_settled_in_session(
            session, tenant=tenant, subject=subject, period=period, include_unscoped=include_unscoped
        )
    return FunderFence(shard, subject, period, uuid.uuid4(), policy.digest, cap), {
        "status": "not_enrolled",
        "settled_usd": opening_settled,
    }
