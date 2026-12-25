"""Evidence-based hourly audit and bounded, resumable recovery of enrolled funders.

This is deliberately separate from usage-summary rollups. Reporting attribution
and admission funding are different projections; neither hourly totals nor an
empty Redis key can be used to grant headroom. Only the existing privileged
generation reconstruction publishes recovered authority.
"""

import asyncio
import time
from typing import Any, Literal

import sqlalchemy as sa

from agentflow_core.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderRedisAuthority
from agentflow_core.budget.funder_delivery import SessionFactory, bounded_session, fence_from_row, require_tenant
from agentflow_core.budget.funder_rebuild import RebuildPending, rebuild_funder
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.observability.enhanced_logger import get_logger

ReconciliationResult = Literal["matched", "busy", "recovered", "checkpointed"]
RECONCILIATION_ACTOR = "agentflow-hourly-funder-reconciliation"
logger = get_logger()


async def _snapshot(sessions: SessionFactory, fence: FunderFence) -> dict[str, Any]:
    async with bounded_session(sessions) as session:
        row = (
            (
                await session.execute(
                    sa.text("""
            SELECT a.generation, a.epoch, a.policy_digest, a.cap_usd, a.status, a.replay_cutoff,
                coalesce(s.enrollment,0) AS enrollment, coalesce(s.event_sequence,0) AS event_sequence,
                coalesce(s.settled,0)+coalesce(r.opening_settled_usd,0) AS settled,
                coalesce(s.reserved,0) AS reserved,
                coalesce(s.active,0) AS active,
                coalesce(s.preparing,false) AS preparing,
                EXISTS(SELECT 1 FROM funder_delivery_events d JOIN funder_attempt_bindings b USING(attempt_id)
                    WHERE b.subject_key=a.subject_key AND b.period_start=a.period_start
                        AND d.sequence>a.replay_cutoff AND d.delivered_generation IS NULL) AS pending
            FROM funder_authorities a
            LEFT JOIN LATERAL (SELECT opening_settled_usd
                FROM funder_rebuild_runs
                WHERE subject_key=a.subject_key AND period_start=a.period_start AND generation=a.generation
                    AND completed_at IS NOT NULL AND opening_revision=a.opening_revision
                ORDER BY epoch DESC LIMIT 1) r ON true
            LEFT JOIN LATERAL (
                SELECT max(b.enrollment_order) AS enrollment, max(e.sequence) AS event_sequence,
                    sum(CASE WHEN e.kind IS NOT NULL THEN e.budget_charge_usd ELSE 0 END) AS settled,
                    sum(CASE WHEN e.kind IS NULL THEN b.ceiling_usd ELSE 0 END) AS reserved,
                    count(*) FILTER (WHERE e.kind IS NULL) AS active,
                    bool_or(p.phase='pre_dispatch') AS preparing
                FROM funder_attempt_bindings b JOIN provider_attempt_evidence p USING(attempt_id)
                LEFT JOIN LATERAL (SELECT sequence,kind,budget_charge_usd FROM funder_delivery_events
                    WHERE attempt_id=b.attempt_id ORDER BY sequence DESC LIMIT 1) e ON true
                WHERE b.subject_key=a.subject_key AND b.period_start=a.period_start
            ) s ON true
            WHERE a.tenant_name=:tenant AND a.subject_key=:subject AND a.period_start=:period
        """),
                    {"tenant": get_current_tenant(), "subject": fence.subject_key, "period": fence.period_start},
                )
            )
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise AuthorityUnavailable("Reconciliation requires an explicitly enrolled funder")
    return dict(row)


async def reconcile_funder(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    fence: FunderFence,
) -> ReconciliationResult:
    """Audit a stable durable interval; defer concurrent changes, never invent drift.

    Two durable snapshots surround the Redis read. Enrollment/event sequences
    are monotonic, and pre-dispatch or unacknowledged outcomes are explicitly
    inconclusive. A rebuild can include pending outcomes safely; a simple total
    comparison cannot. No PostgreSQL session spans Redis I/O.
    """
    require_tenant(get_current_tenant())
    before = await _snapshot(sessions, fence)
    if (before["generation"], before["policy_digest"], before["cap_usd"], before["status"]) != (
        fence.generation,
        fence.policy_digest,
        fence.cap_usd,
        "active",
    ):
        return "busy"
    try:
        live = await authority.read(fence)
    except AuthorityUnavailable:
        live = None
    if live is not None:
        if before["pending"] or before["preparing"]:
            return "busy"
        after = await _snapshot(sessions, fence)
        if before != after:
            return "busy"
        if (live.settled_usd, live.reserved_usd, live.active_attempts) == (
            before["settled"],
            before["reserved"],
            before["active"],
        ):
            return "matched"
    try:
        await rebuild_funder(
            sessions,
            authority,
            fence,
            actor=RECONCILIATION_ACTOR,
            reason="Hourly durable-evidence reconciliation",
            max_pages=1,
        )
    except RebuildPending:
        return "checkpointed"
    return "recovered"


async def reconcile_due_funders(sessions: SessionFactory, authority: FunderRedisAuthority) -> dict[str, int]:
    """At most ten funders per job, each with at most one 100-attempt rebuild page.

    The dedicated lane polls every minute; each healthy funder is due hourly.
    Blocked authorities take precedence over routine active-funder audits.
    Oldest-first timestamps within each class keep recovery work moving even
    when a large tenant has many healthy funders awaiting their first audit.
    This worker resumes its own rebuilds and expired first-use publications that have no recovery owner.
    Operator-requested recoveries and cap-change intents retain their owner.
    """
    tenant = get_current_tenant()
    require_tenant(tenant)
    async with bounded_session(sessions) as session:
        rows = (
            (
                await session.execute(
                    sa.text("""
            SELECT a.*,
                CASE WHEN r.actor=:actor AND r.completed_at IS NULL THEN r.run_id END AS resume_run_id,
                a.lease_until<=clock_timestamp() AS lease_expired,
                r.opening_revision IS NOT NULL AND r.opening_revision<>a.opening_revision AS opening_changed
            FROM funder_authorities a LEFT JOIN funder_rebuild_runs r ON r.run_id=a.lease_token
            WHERE a.tenant_name=:tenant AND (
                (a.status='active' AND (a.reconciled_at IS NULL OR a.reconciled_at<now()-interval '1 hour'))
                OR (a.status='rebuilding' AND (
                    (r.actor=:actor AND r.completed_at IS NULL)
                    OR r.opening_revision<>a.opening_revision
                    OR (a.lease_token IS NULL AND (a.lease_until IS NULL OR a.lease_until<=clock_timestamp())))))
            ORDER BY CASE WHEN a.status='rebuilding' THEN 0 ELSE 1 END,
                a.reconciled_at NULLS FIRST, a.subject_key, a.period_start LIMIT 10
        """),
                    {"tenant": tenant, "actor": RECONCILIATION_ACTOR},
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
        fence = fence_from_row(row)
        try:
            async with asyncio.timeout(remaining):
                if row["resume_run_id"] is not None or row["opening_changed"] or row["status"] == "rebuilding":
                    await rebuild_funder(
                        sessions,
                        authority,
                        fence,
                        actor=RECONCILIATION_ACTOR,
                        reason="Resume bounded hourly reconciliation",
                        resume_run_id=None if row["lease_expired"] or row["opening_changed"] else row["resume_run_id"],
                        max_pages=1,
                    )
                    result = "recovered"
                else:
                    result = await reconcile_funder(sessions, authority, fence)
        except RebuildPending:
            result = "checkpointed"
        except Exception:
            # Cancellation from worker shutdown still propagates. A failed
            # funder does not starve the rest of this tenant's due authorities.
            logger.error(
                "Hourly funder reconciliation unavailable",
                event="budget.funder_reconciliation.unavailable",
                data={"tenant": tenant, "subject": fence.subject_key, "period": str(fence.period_start)},
                exc_info=True,
            )
            result = "unavailable"
        results[result] = results.get(result, 0) + 1
        async with bounded_session(sessions) as session:
            await session.execute(
                sa.text("""
                UPDATE funder_authorities SET reconciled_at=CASE WHEN :busy THEN now()-interval '59 minutes'
                    ELSE now() END WHERE tenant_name=:tenant AND subject_key=:subject AND period_start=:period
            """),
                {
                    "busy": result in {"busy", "unavailable"},
                    "tenant": tenant,
                    "subject": fence.subject_key,
                    "period": fence.period_start,
                },
            )
            await session.commit()
    return results
