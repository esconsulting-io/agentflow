"""Bounded retirement of superseded Redis receipts after audited reconstruction.

Only obsolete generation keys are deleted. Durable attempts, delivery evidence,
checkpoints and the current generation (including unknown exposure) are retained.
"""

from collections.abc import Mapping, Sequence
from dataclasses import replace
import time
from typing import Any
import uuid

import sqlalchemy as sa

from agentflow_core.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderRedisAuthority
from agentflow_core.budget.funder_delivery import (
    SessionFactory,
    bounded_session,
    fence_from_row,
    require_batch,
    require_tenant,
)
from agentflow_core.budget.recovery_role import require_recovery_role
from agentflow_core.database.connection import get_current_tenant

RECLAIM_MAX_PAGES = 64
RECLAIM_SECONDS = 5

# A closed, expired owner cannot serve admission or finish its snapshot. Its
# obsolete predecessors can be removed from retained SQL evidence before a new
# snapshot allocates space. Active authorities still need a covering certificate.
_RETIRABLE = """
    a.lease_until<clock_timestamp() AND r.previous_generation<>r.generation
    AND r.previous_generation<>a.generation AND r.epoch<=c.epoch
    AND ((a.status='active' AND c.completed_at IS NOT NULL
        AND c.opening_revision=a.opening_revision AND r.event_cutoff<=c.event_cutoff
        AND r.enrollment_cutoff<=c.enrollment_cutoff AND r.event_cutoff<=a.replay_cutoff)
      OR (a.status='rebuilding' AND c.completed_at IS NULL))
"""


async def retire_funder_generation(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    fence: FunderFence,
    *,
    run_id: uuid.UUID,
    limit: int = 100,
) -> bool:
    """One page per invocation, <=201 same-slot keys, no SCAN or financial TTL.

    Active authorities require a completed covering replacement. A closed,
    expired reconstruction may reclaim its obsolete predecessors first, without
    acknowledging any financial outcome. SQL evidence and current keys remain.
    Repeated or concurrent pages delete exactly the same obsolete keys.
    """
    require_batch(limit)
    tenant = get_current_tenant()
    require_tenant(tenant)
    async with bounded_session(sessions) as session:
        await require_recovery_role(session)
        run = await _select_retirable_run(session, fence, run_id=run_id, tenant=tenant)
        if run is None or run["current_generation"] != fence.generation:
            raise AuthorityUnavailable("Retirement requires current expired ownership and safe replacement state")
        if run["retired_at"] is not None:
            return True
        bindings = await _select_retirement_bindings(session, fence, run, limit=limit)
        events = await _select_retirement_events(session, fence, run, limit=limit)
    # A newer rebuild can only make this older generation more obsolete. It never
    # makes an old UUID active again. Ordinary engine writes carry the generation.
    old = replace(fence, generation=run["previous_generation"])
    if not run["replacement_ready"]:
        await _require_expired_redis_closure(sessions, authority, fence, run)
    keys = [old.attempt_key(row["attempt_id"]) for row in bindings]
    keys += [old.correction_key(row["event_id"]) for row in events if row["previous_digest"] is not None]
    done = len(bindings) < limit and len(events) < limit
    if done:
        keys.append(f"{old.prefix}:generation:{old.generation}:build")
    if keys:
        await authority.redis.unlink(*keys)
    async with bounded_session(sessions) as session:
        await _record_retirement_progress(session, run, run_id=run_id, bindings=bindings, events=events, done=done)
        await session.commit()
    return done


async def _select_retirable_run(
    session: Any, fence: FunderFence, *, run_id: uuid.UUID, tenant: str | None
) -> Mapping[str, Any] | None:
    return (
        (
            await session.execute(
                sa.text(
                    """
                SELECT r.*, a.generation AS current_generation, a.epoch AS current_epoch,
                    a.lease_until AS current_lease_until,
                    a.status='active' AS replacement_ready
                FROM funder_rebuild_runs r
                JOIN funder_authorities a USING(subject_key, period_start)
                JOIN funder_rebuild_runs c ON c.run_id=a.lease_token AND c.generation=a.generation
                    AND c.epoch=a.epoch
                WHERE r.run_id=:run AND a.tenant_name=:tenant AND a.subject_key=:subject
                  AND a.period_start=:period AND
            """  # noqa: S608  # QRY-5[module-constant]: `_RETIRABLE` is a module-level predicate constant
                    + _RETIRABLE
                ),
                {"run": run_id, "tenant": tenant, "subject": fence.subject_key, "period": fence.period_start},
            )
        )
        .mappings()
        .one_or_none()
    )


async def _select_retirement_bindings(
    session: Any, fence: FunderFence, run: Mapping[str, Any], *, limit: int
) -> Sequence[Mapping[str, Any]]:
    return (
        (
            await session.execute(
                sa.text("""
                SELECT attempt_id, enrollment_order FROM funder_attempt_bindings
                WHERE subject_key=:subject AND period_start=:period AND enrollment_order>:cursor
                  AND enrollment_order<=:cutoff ORDER BY enrollment_order LIMIT :limit
            """),
                {
                    "subject": fence.subject_key,
                    "period": fence.period_start,
                    "cursor": run["retired_binding_cursor"],
                    "cutoff": run["enrollment_cutoff"],
                    "limit": limit,
                },
            )
        )
        .mappings()
        .all()
    )


async def _select_retirement_events(
    session: Any, fence: FunderFence, run: Mapping[str, Any], *, limit: int
) -> Sequence[Mapping[str, Any]]:
    return (
        (
            await session.execute(
                sa.text("""
                SELECT e.event_id, e.sequence, e.previous_digest FROM funder_delivery_events e
                JOIN funder_attempt_bindings b USING(attempt_id)
                WHERE b.subject_key=:subject AND b.period_start=:period AND e.sequence>:cursor
                ORDER BY e.sequence LIMIT :limit
            """),
                {
                    "subject": fence.subject_key,
                    "period": fence.period_start,
                    "cursor": run["retired_event_cursor"],
                    "limit": limit,
                },
            )
        )
        .mappings()
        .all()
    )


async def _require_expired_redis_closure(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    fence: FunderFence,
    run: Mapping[str, Any],
) -> None:
    """Prove a closed, expired owner before reclaiming without a ready replacement."""
    # These reads and UNLINK remain available at Redis maxmemory. Never use
    # an allocating script, reset a balance, or reopen admission to reclaim.
    async with authority.redis.pipeline(transaction=False) as pipe:
        pipe.hmget(fence.prefix + ":recovery", "epoch", "token", "generation", "until")
        pipe.hget(fence.state_key, "blocked")
        pipe.exists(fence.state_key)
        pipe.time()
        guard, blocked, state_exists, clock = await pipe.execute()
    epoch, token, generation, deadline = guard
    # After Redis state loss, no authority can admit work. The durable
    # expired deadline also fences delayed BEGINs, so absent closure keys
    # must not prevent reconstruction from the retained SQL ledger.
    state_lost = guard == [None, None, None, None] and not state_exists
    if state_lost:
        if run["current_lease_until"].timestamp() > clock[0]:
            raise AuthorityUnavailable("Reclamation requires expired ownership on both clocks")
    elif (
        not epoch
        or not epoch.isascii()
        or not epoch.isdecimal()
        or int(epoch) > run["current_epoch"]
        or blocked != token
        or not deadline
        or not deadline.isascii()
        or not deadline.isdecimal()
        or int(deadline) > clock[0]
    ):
        raise AuthorityUnavailable("Reclamation requires the matching expired Redis closure")
    else:
        # OOM may have prevented BEGIN for newer SQL owners. The older
        # expired Redis closure must still identify a retained durable run.
        try:
            owner_token, owner_generation = uuid.UUID(token), uuid.UUID(generation)
        except (ValueError, TypeError, AttributeError) as exc:
            raise AuthorityUnavailable("Reclamation requires the matching expired Redis closure") from exc
        if str(owner_token) != token or str(owner_generation) != generation:
            raise AuthorityUnavailable("Reclamation requires the matching expired Redis closure")
        async with bounded_session(sessions) as session:
            known = await session.scalar(
                sa.text("""
                    SELECT EXISTS(SELECT FROM funder_rebuild_runs WHERE subject_key=:subject
                        AND period_start=:period AND run_id=:token
                        AND epoch=:epoch AND generation=:generation)
                """),
                {
                    "subject": fence.subject_key,
                    "period": fence.period_start,
                    "token": owner_token,
                    "epoch": int(epoch),
                    "generation": owner_generation,
                },
            )
        if not known:
            raise AuthorityUnavailable("Reclamation requires the matching expired Redis closure")


async def _record_retirement_progress(
    session: Any,
    run: Mapping[str, Any],
    *,
    run_id: uuid.UUID,
    bindings: Sequence[Mapping[str, Any]],
    events: Sequence[Mapping[str, Any]],
    done: bool,
) -> None:
    # Remove cutoff-covered intents from the due index in bounded pages.
    # Post-cutoff outcomes must still be delivered; never acknowledge those.
    if run["replacement_ready"]:
        await session.execute(
            sa.text("""
            UPDATE funder_delivery_events SET delivered_generation=:generation,
                claim_token=NULL, claim_until=NULL
            WHERE event_id=ANY(CAST(:ids AS uuid[])) AND sequence<=:cutoff
              AND delivered_generation IS NULL
        """),
            {
                "generation": run["current_generation"],
                "ids": [row["event_id"] for row in events],
                "cutoff": run["event_cutoff"],
            },
        )
    await session.execute(
        sa.text("""
            UPDATE funder_rebuild_runs SET
                retired_binding_cursor=greatest(retired_binding_cursor, :bindings),
                retired_event_cursor=greatest(retired_event_cursor, :events),
                retired_at=CASE WHEN :done THEN coalesce(retired_at, now()) ELSE retired_at END
            WHERE run_id=:run
        """),
        {
            "run": run_id,
            "bindings": bindings[-1]["enrollment_order"] if bindings else run["retired_binding_cursor"],
            "events": events[-1]["sequence"] if events else run["retired_event_cursor"],
            "done": done,
        },
    )


async def retire_due_funder_generations(
    sessions: SessionFactory, authority: FunderRedisAuthority, *, limit: int = 100
) -> str:
    """Drain closed predecessors before reconstruction; active cleanup stays one page."""
    require_batch(limit)
    tenant = get_current_tenant()
    require_tenant(tenant)
    deadline = time.monotonic() + RECLAIM_SECONDS
    reclaimed = False
    for _ in range(RECLAIM_MAX_PAGES):
        async with bounded_session(sessions) as session:
            await require_recovery_role(session)
            row = (
                (
                    await session.execute(
                        sa.text(
                            """
                SELECT a.*,r.run_id FROM funder_rebuild_runs r
                JOIN funder_authorities a USING(subject_key,period_start)
                JOIN funder_rebuild_runs c ON c.run_id=a.lease_token AND c.generation=a.generation
                    AND c.epoch=a.epoch
                WHERE a.tenant_name=:tenant AND r.retired_at IS NULL AND
            """  # noqa: S608  # QRY-5[module-constant]: `_RETIRABLE` is a module-level predicate constant
                            + _RETIRABLE
                            + """
                ORDER BY r.started_at,r.run_id LIMIT 1
            """
                        ),
                        {"tenant": tenant},
                    )
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return "completed" if reclaimed else "idle"
        done = await retire_funder_generation(
            sessions, authority, fence_from_row(row), run_id=row["run_id"], limit=limit
        )
        if row["status"] == "active":
            return "completed" if done else "checkpointed"
        reclaimed = True
        if time.monotonic() >= deadline:
            break
    return "reclaiming"
