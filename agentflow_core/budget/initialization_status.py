"""Bounded, read-only initialization evidence for one verified budget context."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import date
import hashlib
import json
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from agentflow_core.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderState
from agentflow_core.budget.funder_delivery import SessionFactory, fence_from_row, require_tenant
from agentflow_core.budget.identity import TenantShardIdentity, canonical_budget_subject_key
from agentflow_core.budget.policy import BudgetPolicyDocument, require_single_funder_policy
from agentflow_core.database.bounded_transaction import TimeoutProfile, apply_profile
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.plugins.budget_context import BudgetContext

PolicyState = Literal["present", "missing", "inconsistent"]
AuthorityState = Literal["absent", "rebuilding", "active", "retired", "unavailable"]
Reason = Literal[
    "ready",
    "policy_missing",
    "policy_inconsistent",
    "policy_unsupported",
    "authority_absent",
    "authority_rebuilding",
    "authority_retired",
    "context_mismatch",
    "database_unavailable",
    "permission_denied",
    "live_not_checked",
    "live_unavailable",
]
LiveReader = Callable[[FunderFence], Awaitable[FunderState]]


@dataclass(frozen=True, slots=True)
class BudgetInitializationStatus:
    tenant_name: str
    environment: str
    subject_key: str
    policy_template_id: str
    period_start: date
    # None means the database could not be inspected, never a missing policy.
    policy_state: PolicyState | None
    authority_state: AuthorityState
    live_verification: Literal["verified", "unavailable", "not_checked"]
    reason: Reason

    @property
    def ready(self) -> bool:
        """Snapshot of usable authority, not a reservation or enforcement flag."""
        return (
            self.policy_state == "present"
            and self.authority_state == "active"
            and self.live_verification == "verified"
            and self.reason == "ready"
        )


async def inspect_budget_initialization(
    sessions: SessionFactory,
    *,
    context: BudgetContext,
    environment: str,
    period_start: date,
    live_reader: LiveReader | None = None,
) -> BudgetInitializationStatus:
    """Inspect one context: three SQL statements and at most one bounded Redis read.

    The caller supplies a tenant-bound factory and canonical resolved context.
    No directory discovery, repair, receipts, locks or initialization occurs.
    Permission/connection failures are unavailable evidence, never empty state.
    """
    tenant = get_current_tenant()
    require_tenant(tenant)
    assert tenant is not None
    shard = TenantShardIdentity.from_tenant_database(environment=environment, tenant_database=tenant)
    if environment != shard.environment or type(period_start) is not date or period_start.day != 1:
        raise ValueError("Initialization inspection requires exact environment and first-of-month date")
    subject = canonical_budget_subject_key(context)
    if context.funder_subject.subject_type == "tenant" and context.funder_subject.subject_id != tenant:
        raise ValueError("Budget context does not belong to the active tenant")

    try:
        async with asyncio.timeout(10), sessions() as session:
            await session.execute(sa.text("SET TRANSACTION READ ONLY"))
            await apply_profile(session, TimeoutProfile.DIAGNOSTIC_READ)
            row = (
                (
                    await session.execute(
                        sa.text("""
                SELECT p.active_version, v.policy_document, v.policy_digest AS document_digest,
                    EXISTS (SELECT 1 FROM budget_policy_versions WHERE policy_id=:policy) AS has_versions,
                    EXISTS (SELECT 1 FROM funder_authorities WHERE policy_template_id=:policy) AS has_authority,
                    a.tenant_name, a.environment, a.shard_key, a.subject_key, a.period_start,
                    a.generation, a.policy_digest, a.cap_usd, a.status, a.policy_template_id,
                    a.has_cap_override, a.cap_scope_provider, a.cap_scope_type, a.cap_scope_id
                FROM (SELECT 1) requested
                LEFT JOIN budget_policy_active p ON p.policy_id=:policy
                LEFT JOIN budget_policy_versions v ON v.policy_id=p.policy_id AND v.version=p.active_version
                LEFT JOIN funder_authorities a ON a.subject_key=:subject AND a.period_start=:period
            """),
                        {"policy": context.policy_template_id, "subject": subject, "period": period_start},
                    )
                )
                .mappings()
                .one()
            )
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        reason: Reason = (
            "permission_denied"
            if getattr(getattr(exc, "orig", None), "sqlstate", None) == "42501"
            else "database_unavailable"
        )
        return BudgetInitializationStatus(
            tenant,
            environment,
            subject,
            context.policy_template_id,
            period_start,
            None,
            "unavailable",
            "not_checked",
            reason,
        )

    return await inspect_initialization_row(
        context=context, environment=environment, period_start=period_start, row=row, live_reader=live_reader
    )


async def inspect_initialization_row(
    *,
    context: BudgetContext,
    environment: str,
    period_start: date,
    row: Mapping[str, Any],
    live_reader: LiveReader | None = None,
) -> BudgetInitializationStatus:
    """Interpret a verified tenant-bound row using the shared inspection contract.

    Bounded operator inventory batches SQL before invoking this interpreter;
    provider admission and worker callers retain the single-context accessor.
    """
    tenant = get_current_tenant()
    require_tenant(tenant)
    assert tenant is not None
    shard = TenantShardIdentity.from_tenant_database(environment=environment, tenant_database=tenant)
    if environment != shard.environment or type(period_start) is not date or period_start.day != 1:
        raise ValueError("Initialization inspection requires exact environment and first-of-month date")
    subject = canonical_budget_subject_key(context)
    if context.funder_subject.subject_type == "tenant" and context.funder_subject.subject_id != tenant:
        raise ValueError("Budget context does not belong to the active tenant")

    def outcome(
        policy: PolicyState | None,
        authority: AuthorityState,
        reason: Reason,
        live: Literal["verified", "unavailable", "not_checked"] = "not_checked",
    ) -> BudgetInitializationStatus:
        return BudgetInitializationStatus(
            tenant, environment, subject, context.policy_template_id, period_start, policy, authority, live, reason
        )

    state: AuthorityState = row["status"] if row["status"] is not None else "absent"
    if state not in {"absent", "rebuilding", "active", "retired"}:
        return outcome(None, "unavailable", "context_mismatch")
    if row["active_version"] is None:
        if row["has_versions"] or row["has_authority"]:
            return outcome("inconsistent", state, "policy_inconsistent")
        return outcome("missing", state, "policy_missing")
    try:
        document = BudgetPolicyDocument.model_validate(row["policy_document"])
        raw = json.dumps(row["policy_document"], sort_keys=True, separators=(",", ":"))
        if hashlib.sha256(raw.encode()).hexdigest() != row["document_digest"]:
            return outcome("inconsistent", state, "policy_inconsistent")
    except ValueError:
        return outcome("inconsistent", state, "policy_inconsistent")
    try:
        require_single_funder_policy(document)
    except ValueError:
        return outcome("present", state, "policy_unsupported")
    if state == "absent":
        return outcome("present", state, "authority_absent")
    # A tenant pool can be enrolled unscoped by the worker, or with a product
    # owner by enrollment. An inherited product path alone does not add an owner
    # to an unscoped pool; a saved owner must still match the resolved path.
    scoped_owner = context.funder_subject.subject_type != "tenant" or row["cap_scope_provider"] is not None
    cap_scope = context.allowance_override_scope or (
        context.override_path[-1] if context.override_path and scoped_owner else None
    )
    cap = context.allowance_override_usd if context.allowance_override_usd is not None else document.monthly_cap_usd
    try:
        fence = fence_from_row(row)
    except ValueError:
        return outcome("present", "unavailable", "context_mismatch")
    if (
        row["tenant_name"] != tenant
        or fence.shard != shard
        or row["policy_template_id"] != context.policy_template_id
        or row["has_cap_override"] != (context.allowance_override_usd is not None)
        or (row["cap_scope_provider"], row["cap_scope_type"], row["cap_scope_id"])
        != ((cap_scope.provider, cap_scope.scope_type, cap_scope.scope_id) if cap_scope else (None, None, None))
        or fence.cap_usd != cap
    ):
        return outcome("present", state, "context_mismatch")
    if state == "rebuilding":
        return outcome("present", state, "authority_rebuilding")
    if state == "retired":
        return outcome("present", state, "authority_retired")
    if live_reader is None:
        return outcome("present", state, "live_not_checked")
    # policy_digest fences authority transitions, including cap edits; it is
    # not necessarily the active template document's digest. Verify this exact
    # durable fence against Redis rather than comparing those distinct hashes.
    try:
        async with asyncio.timeout(3):
            live = await live_reader(fence)
        if live.fence != fence:
            return outcome("present", state, "live_unavailable", "unavailable")
    except (AuthorityUnavailable, OSError, TimeoutError):
        return outcome("present", state, "live_unavailable", "unavailable")
    return outcome("present", state, "ready", "verified")
