"""Bounded retirement of superseded Redis receipts after audited reconstruction.

Only obsolete generation keys are deleted. Durable attempts, delivery evidence,
checkpoints and the current generation (including unknown exposure) are retained.
"""

from dataclasses import replace
import uuid

import sqlalchemy as sa

from framework.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderRedisAuthority
from framework.budget.funder_delivery import SessionFactory, bounded_session, require_batch, require_tenant
from framework.budget.funder_rebuild import require_recovery_role
from framework.database.connection import get_current_tenant


async def retire_funder_generation(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    fence: FunderFence,
    *,
    run_id: uuid.UUID,
    limit: int = 100,
) -> bool:
    """One page per invocation, <=202 same-slot keys, no SCAN or financial TTL.

    A completed rebuild is the replacement proof. The operator lease must expire
    first, so delayed old rebuild commands cannot recreate retired receipts.
    Repeated or concurrent pages delete exactly the same obsolete keys.
    """
    require_batch(limit)
    tenant = get_current_tenant()
    require_tenant(tenant)
    async with bounded_session(sessions) as session:
        await require_recovery_role(session)
        run = (
            (
                await session.execute(
                    sa.text("""
                SELECT r.*, a.generation AS current_generation FROM funder_rebuild_runs r
                JOIN funder_authorities a USING(subject_key, period_start)
                WHERE r.run_id=:run AND a.tenant_name=:tenant AND a.subject_key=:subject
                  AND a.period_start=:period AND r.completed_at IS NOT NULL
                  AND r.epoch<=a.epoch AND r.event_cutoff<=a.replay_cutoff AND a.status='active'
                  AND a.lease_until < clock_timestamp()
            """),
                    {"run": run_id, "tenant": tenant, "subject": fence.subject_key, "period": fence.period_start},
                )
            )
            .mappings()
            .one_or_none()
        )
        if run is None or run["current_generation"] != fence.generation:
            raise AuthorityUnavailable("Retirement requires the current audited replacement and expired operator lease")
        if run["previous_generation"] == run["generation"]:
            raise AuthorityUnavailable("Initialization does not authorize deleting the active generation")
        if run["retired_at"] is not None:
            return True
        bindings = (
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
        events = (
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
    # A newer rebuild can only make this older generation more obsolete. It never
    # makes an old UUID active again. Ordinary engine writes carry the generation.
    old = replace(fence, generation=run["previous_generation"])
    keys = [old.attempt_key(row["attempt_id"]) for row in bindings]
    keys += [old.correction_key(row["event_id"]) for row in events if row["previous_digest"] is not None]
    done = len(bindings) < limit and len(events) < limit
    if done:
        keys.append(f"{old.prefix}:generation:{old.generation}:build")
    if keys:
        await authority.redis.unlink(*keys)
    async with bounded_session(sessions) as session:
        # Remove cutoff-covered intents from the due index in bounded pages.
        # Post-cutoff outcomes must still be delivered; never acknowledge those.
        await session.execute(
            sa.text("""
            UPDATE funder_delivery_events SET delivered_generation=:generation,
                claim_token=NULL, claim_until=NULL
            WHERE event_id=ANY(CAST(:ids AS uuid[])) AND sequence<=:cutoff
              AND delivered_generation IS NULL
        """),
            {
                "generation": run["generation"],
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
        await session.commit()
    return done
