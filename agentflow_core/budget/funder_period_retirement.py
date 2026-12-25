"""Bounded closed-month receipt cleanup; balances and immutable SQL evidence remain.

A fresh, empty-hold rebuild certifies closure. Higher recovery epochs fence delayed
rebuild commands; old workers see a blocked authority. Late evidence reopens it in
SQL and the ordinary reconciliation lane reconstructs a new generation.
"""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

import sqlalchemy as sa

from agentflow_core.budget import user_reconciliation
from agentflow_core.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderRedisAuthority
from agentflow_core.budget.funder_delivery import SessionFactory, bounded_session, fence_from_row, require_tenant
from agentflow_core.budget.funder_rebuild import _run_script
from agentflow_core.budget.recovery_role import require_recovery_role
from agentflow_core.budget.user_reconciliation import reconcile_users
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.database.queue_claim import skip_locked_claim
from agentflow_core.utils.usd import usd_units

_CLOSE = """
for i=1,2 do
 if redis.call('TYPE',KEYS[i]).ok~='hash' or redis.call('PTTL',KEYS[i])~=-1 then return 'missing' end
end
local epoch=tonumber(redis.call('HGET',KEYS[1],'epoch') or '')
if not epoch or epoch<0 then return 'corrupt' end
if epoch>tonumber(ARGV[1]) then return 'existing' end
if epoch==tonumber(ARGV[1]) and redis.call('HGET',KEYS[1],'token')~=ARGV[2] then return 'stale' end
local s=redis.call('HMGET',KEYS[2],'schema','generation','policy','cap','settled','reserved','active','blocked')
if s[1]~='1' or s[2]~=ARGV[3] or s[3]~=ARGV[4] or s[4]~=ARGV[5]
 or s[5]~=ARGV[6] or s[6]~='0' or s[7]~='0' then return 'mismatch' end
if s[8] and s[8]~='retired:'..ARGV[2] then return 'blocked' end
redis.call('HSET',KEYS[1],'epoch',ARGV[1],'token',ARGV[2],'generation',ARGV[3],'until','0')
redis.call('HSET',KEYS[2],'blocked','retired:'..ARGV[2])
return 'applied'
"""

_DELETE = """
if redis.call('TYPE',KEYS[1]).ok~='hash' or redis.call('PTTL',KEYS[1])~=-1 then return 'missing' end
if redis.call('HGET',KEYS[1],'generation')==ARGV[1] and not redis.call('HGET',KEYS[1],'blocked') then
 return 'active'
end
for i=2,#KEYS do redis.call('UNLINK',KEYS[i]) end
return 'applied'
"""


async def _stage(sessions: SessionFactory) -> str:
    tenant = get_current_tenant()
    require_tenant(tenant)
    async with bounded_session(sessions) as session:
        await require_recovery_role(session)
        # The authority lock fences bindings and terminal writers. Only one
        # candidate is inspected per poll; no transaction spans Redis I/O.
        row = (
            (
                await session.execute(
                    skip_locked_claim("""
            SELECT a.*,r.run_id,r.epoch AS certified_epoch,r.completed_at,
                r.enrollment_cutoff,r.event_cutoff,r.settled_usd,
                r.reserved_usd,r.active_attempts,r.opening_revision AS certified_opening_revision
            FROM funder_authorities a
            LEFT JOIN LATERAL (SELECT * FROM funder_rebuild_runs r
                WHERE r.subject_key=a.subject_key AND r.period_start=a.period_start
                    AND r.generation=a.generation AND r.completed_at IS NOT NULL
                ORDER BY r.epoch DESC LIMIT 1) r ON true
            WHERE a.tenant_name=:tenant AND a.status='active'
                AND a.period_start+interval '1 month 30 days'<clock_timestamp()
                AND NOT EXISTS(SELECT FROM provider_attempt_evidence p
                    JOIN funder_attempt_bindings b USING(attempt_id)
                    WHERE b.subject_key=a.subject_key AND b.period_start=a.period_start
                      AND p.tenant_name=a.tenant_name AND p.budget_subject_key=a.subject_key
                      AND p.budget_period_start=a.period_start AND p.phase IN ('pre_dispatch','dispatchable','unknown'))
            ORDER BY a.period_start,a.subject_key LIMIT 1 FOR UPDATE OF a SKIP LOCKED
        """),
                    {"tenant": tenant},
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return "idle"
        params = {"subject": row["subject_key"], "period": row["period_start"]}
        fresh = await session.scalar(
            sa.text("""
            SELECT :completed > clock_timestamp()-interval '15 minutes'
                AND :completed > CAST(:period AS date)+interval '1 month 30 days'
                AND NOT EXISTS(SELECT FROM funder_attempt_bindings
                    WHERE subject_key=:subject AND period_start=:period AND enrollment_order>:bindings)
                AND NOT EXISTS(SELECT FROM funder_delivery_events e JOIN funder_attempt_bindings b USING(attempt_id)
                    WHERE b.subject_key=:subject AND b.period_start=:period AND e.sequence>:events)
        """),
            {
                **params,
                "completed": row["completed_at"],
                "bindings": row["enrollment_cutoff"],
                "events": row["event_cutoff"],
            },
        )
        if not (
            fresh
            and row["certified_epoch"] == row["epoch"]
            and row["certified_opening_revision"] == row["opening_revision"]
            and row["reserved_usd"] == 0
            and row["active_attempts"] == 0
        ):
            await session.execute(
                sa.text("""
                UPDATE funder_authorities SET status='rebuilding',lease_token=NULL,lease_until=NULL,reconciled_at=NULL
                WHERE subject_key=:subject AND period_start=:period
            """),
                params,
            )
            await session.commit()
            return "audit_requested"
        await session.execute(
            sa.text("""
            INSERT INTO funder_period_retirements(run_id,close_epoch) VALUES(:run,:epoch)
        """),
            {"run": row["run_id"], "epoch": row["epoch"] + 1},
        )
        await session.execute(
            sa.text("""
            UPDATE funder_authorities SET status='retired',epoch=epoch+1,lease_token=:run,lease_until=NULL
            WHERE subject_key=:subject AND period_start=:period
        """),
            {**params, "run": row["run_id"]},
        )
        await session.commit()
        return "staged"


async def retire_closed_funder_receipts(sessions: SessionFactory, authority: FunderRedisAuthority) -> str:
    """One scope/page per poll; final member baseline rebuild precedes durable completion."""
    tenant = get_current_tenant()
    require_tenant(tenant)
    async with bounded_session(sessions) as session:
        await require_recovery_role(session)
        # Terminal writers retain their shared scope lock. Reopen after their
        # commit, rather than upgrading that lock in a receipt trigger (which
        # deadlocks concurrent late corrections to different attempts).
        reopened = await _reopen_late_evidence_authority(session, tenant=tenant)
        if reopened is not None:
            await session.commit()
            return "reopened"
        row = await _select_pending_retirement(session, tenant=tenant)
    if row is None:
        return await _stage(sessions)
    fence = replace(fence_from_row(row), generation=row["certified_generation"])
    await _close_certified_generation(sessions, authority, fence, row)
    params = {
        "subject": fence.subject_key,
        "period": fence.period_start,
        "epoch": row["certified_epoch"],
        "cursor": row["generation_cursor"],
    }
    async with bounded_session(sessions) as session:
        generation = await session.scalar(
            sa.text("""
            SELECT generation FROM (
                SELECT generation FROM funder_rebuild_runs
                    WHERE subject_key=:subject AND period_start=:period AND epoch<=:epoch
                UNION SELECT previous_generation FROM funder_rebuild_runs
                    WHERE subject_key=:subject AND period_start=:period AND epoch<=:epoch
            ) g WHERE CAST(:cursor AS uuid) IS NULL OR generation>CAST(:cursor AS uuid)
            ORDER BY generation LIMIT 1
        """),
            params,
        )
        if generation is not None:
            bindings, events = await _select_generation_receipt_page(session, params, row)
    if generation is None:
        await _complete_member_compaction(sessions, authority, fence, row)
        return "completed"
    target = replace(fence, generation=generation)
    keys = [target.attempt_key(b["attempt_id"]) for b in bindings]
    keys += [target.correction_key(e["event_id"]) for e in events if e["previous_digest"] is not None]
    done = len(bindings) < 100 and len(events) < 100
    if done:
        keys.append(f"{target.prefix}:generation:{generation}:build")
    await _run_script(authority, _DELETE, [target.state_key, *keys], [str(generation)])
    async with bounded_session(sessions) as session:
        await session.execute(
            sa.text("""
            UPDATE funder_period_retirements SET
                generation_cursor=CASE WHEN :done THEN :generation ELSE generation_cursor END,
                binding_cursor=CASE WHEN :done THEN 0 ELSE greatest(binding_cursor,:binding) END,
                event_cursor=CASE WHEN :done THEN 0 ELSE greatest(event_cursor,:event) END
            WHERE run_id=:run AND completed_at IS NULL AND generation_cursor IS NOT DISTINCT FROM CAST(:cursor AS uuid)
        """),
            {
                "run": row["run_id"],
                "cursor": row["generation_cursor"],
                "done": done,
                "generation": generation,
                "binding": bindings[-1]["enrollment_order"] if bindings else row["binding_cursor"],
                "event": events[-1]["sequence"] if events else row["event_cursor"],
            },
        )
        await session.commit()
    return "checkpointed"


async def _reopen_late_evidence_authority(session: Any, *, tenant: str | None) -> Any:
    return await session.scalar(
        skip_locked_claim("""
            WITH due AS (
                SELECT a.subject_key,a.period_start FROM funder_authorities a
                JOIN funder_rebuild_runs r ON r.run_id=a.lease_token
                WHERE a.tenant_name=:tenant AND a.status='retired'
                    AND r.completed_at IS NOT NULL AND r.generation=a.generation AND a.epoch=r.epoch+1
                    AND EXISTS(SELECT FROM funder_delivery_events e JOIN funder_attempt_bindings b USING(attempt_id)
                        WHERE b.subject_key=a.subject_key AND b.period_start=a.period_start
                            AND e.sequence>r.event_cutoff)
                ORDER BY a.period_start,a.subject_key LIMIT 1 FOR UPDATE OF a SKIP LOCKED
            ) UPDATE funder_authorities a SET status='rebuilding',lease_token=NULL,lease_until=NULL,reconciled_at=NULL
              FROM due WHERE a.subject_key=due.subject_key AND a.period_start=due.period_start
              RETURNING a.subject_key
        """),
        {"tenant": tenant},
    )


async def _select_pending_retirement(session: Any, *, tenant: str | None) -> Mapping[str, Any] | None:
    return (
        (
            await session.execute(
                sa.text("""
            SELECT a.*,r.run_id,r.epoch AS certified_epoch,r.generation AS certified_generation,
                r.enrollment_cutoff,r.event_cutoff,r.settled_usd,t.close_epoch,
                t.generation_cursor,t.binding_cursor,t.event_cursor
            FROM funder_period_retirements t JOIN funder_rebuild_runs r USING(run_id)
            JOIN funder_authorities a USING(subject_key,period_start)
            WHERE a.tenant_name=:tenant AND (
                t.completed_at IS NULL OR (t.member_compacted_at IS NULL
                    AND a.status='retired' AND a.lease_token=t.run_id
                    AND a.generation=r.generation AND a.epoch=r.epoch+1))
            ORDER BY t.started_at,t.run_id LIMIT 1
        """),
                {"tenant": tenant},
            )
        )
        .mappings()
        .one_or_none()
    )


async def _close_certified_generation(
    sessions: SessionFactory, authority: FunderRedisAuthority, fence: FunderFence, row: Mapping[str, Any]
) -> None:
    """Close the certified Redis generation, or send a missing/corrupt state back to reconstruction."""
    try:
        await _run_script(
            authority,
            _CLOSE,
            [f"{fence.prefix}:recovery", fence.state_key],
            [
                row["close_epoch"],
                str(row["run_id"]),
                str(fence.generation),
                fence.policy_digest,
                usd_units(fence.cap_usd),
                usd_units(row["settled_usd"]),
            ],
        )
    except AuthorityUnavailable:
        # Missing/corrupt Redis is reconstructed from the retained ledger. A
        # transient transport error propagates without changing the checkpoint.
        async with bounded_session(sessions) as session:
            await session.execute(
                sa.text("""
                UPDATE funder_authorities SET status='rebuilding',lease_token=NULL,lease_until=NULL,reconciled_at=NULL
                WHERE subject_key=:subject AND period_start=:period AND status='retired'
                    AND epoch=:epoch AND lease_token=:run
            """),
                {
                    "subject": fence.subject_key,
                    "period": fence.period_start,
                    "epoch": row["close_epoch"],
                    "run": row["run_id"],
                },
            )
            await session.commit()
        raise


async def _select_generation_receipt_page(
    session: Any, params: Mapping[str, Any], row: Mapping[str, Any]
) -> tuple[Sequence[Mapping[str, Any]], Sequence[Mapping[str, Any]]]:
    bindings = (
        (
            await session.execute(
                sa.text("""
                SELECT attempt_id,enrollment_order FROM funder_attempt_bindings
                WHERE subject_key=:subject AND period_start=:period AND enrollment_order>:binding
                    AND enrollment_order<=:cutoff ORDER BY enrollment_order LIMIT 100
            """),
                {**params, "binding": row["binding_cursor"], "cutoff": row["enrollment_cutoff"]},
            )
        )
        .mappings()
        .all()
    )
    events = (
        (
            await session.execute(
                sa.text("""
                SELECT e.event_id,e.sequence,e.previous_digest FROM funder_delivery_events e
                JOIN funder_attempt_bindings b USING(attempt_id)
                WHERE b.subject_key=:subject AND b.period_start=:period AND e.sequence>:event AND e.sequence<=:cutoff
                ORDER BY e.sequence LIMIT 100
            """),
                {**params, "event": row["event_cursor"], "cutoff": row["event_cutoff"]},
            )
        )
        .mappings()
        .all()
    )
    return bindings, events


async def _complete_member_compaction(
    sessions: SessionFactory, authority: FunderRedisAuthority, fence: FunderFence, row: Mapping[str, Any]
) -> None:
    # Retain the existing pending checkpoint until both member projections
    # include the closed period without its now-redundant replay journals.
    # These full ledger reads/publications run with no managed PG lease held.

    if not await reconcile_users(
        sessions, authority, tenant_id=row["tenant_name"], shard=fence.shard, period_start=fence.period_start
    ):
        raise AuthorityUnavailable("User baseline changed during receipt retirement")
    if not await user_reconciliation.reconcile_runs(
        sessions, authority, tenant_id=row["tenant_name"], shard=fence.shard
    ):
        raise AuthorityUnavailable("Run baseline changed during receipt retirement")
    async with bounded_session(sessions) as session:
        await session.execute(
            sa.text("""UPDATE funder_period_retirements SET completed_at=coalesce(completed_at,now()),
                    member_compacted_at=coalesce(member_compacted_at,now()) WHERE run_id=:run"""),
            {"run": row["run_id"]},
        )
        await session.commit()
