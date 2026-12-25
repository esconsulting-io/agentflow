"""Committed outcome delivery; short tenant transactions, bounded Redis work.

Enrollment is explicit and precedes Redis reserve; admission calls it. Terminal hooks below run only for
enrolled attempts, so deploying this module does not activate a new authority for existing chats.
"""

from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from decimal import Decimal
import json
import time
from typing import Any
import uuid

import sqlalchemy as sa
from sqlalchemy.engine import RowMapping

from agentflow_core.budget.funder_authority import AuthorityUnavailable, FunderFence, FunderRedisAuthority
from agentflow_core.budget.identity import TenantShardIdentity
from agentflow_core.budget.policy import exact_usd
from agentflow_core.budget.run_budget import RunCounter, RunRedisCounter
from agentflow_core.budget.user_redis import UserCounter, UserRedisCounter
from agentflow_core.database.bounded_transaction import TimeoutProfile, apply_profile
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.database.queue_claim import skip_locked_claim
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_principals import has_individual_budget
from agentflow_core.usage_contracts.canonical_json import canonical_json_digest
from agentflow_core.usage_contracts.llm_usage_outbox import LlmUsageOutboxPayload
from agentflow_core.utils.usd import usd_units

SessionFactory = Callable[[], AbstractAsyncContextManager[Any]]
MAX_BATCH = 100
STALE_AGE_SECONDS = 300
logger = get_logger()


@asynccontextmanager
async def bounded_session(sessions: SessionFactory):
    """Recovery never inherits an unbounded database statement/lock timeout."""
    async with sessions() as session:
        await apply_profile(session, TimeoutProfile.RECOVERY)
        yield session


def require_tenant(tenant_id: str | None) -> None:
    if not tenant_id or tenant_id != get_current_tenant():
        raise ValueError("Funder recovery does not belong to the active tenant")


def require_batch(limit: int) -> None:
    if type(limit) is not int or not 1 <= limit <= MAX_BATCH:
        raise ValueError("Funder recovery batch must be an integer in 1..100")


def fence_from_row(row: Any) -> FunderFence:
    return FunderFence(
        shard=TenantShardIdentity(environment=row["environment"], tenant_shard_key=row["shard_key"]),
        subject_key=row["subject_key"],
        period_start=row["period_start"],
        generation=row["generation"],
        policy_digest=row["policy_digest"],
        cap_usd=row["cap_usd"],
    )


async def _lock_enrollment_attempt(session: Any, *, tenant_id: str, attempt_id: uuid.UUID) -> RowMapping:
    require_tenant(tenant_id)
    return (
        (
            await session.execute(
                sa.text("""
        SELECT attempt_id, tenant_name, budget_subject_key, budget_period_start,
               evidence_digest, reserved_ceiling_usd, phase
        FROM provider_attempt_evidence WHERE attempt_id=:attempt AND tenant_name=:tenant FOR UPDATE
    """),
                {"attempt": attempt_id, "tenant": tenant_id},
            )
        )
        .mappings()
        .one()
    )


async def _check_enrollment_authority(session: Any, attempt: RowMapping, fence: FunderFence) -> Decimal:
    """Lock the authority after the caller has locked the attempt in this transaction."""
    tenant_id = attempt["tenant_name"]
    require_tenant(tenant_id)
    # Match terminal writers: attempt first, then scope. Taking these in the
    # reverse order can deadlock with a queued exclusive rebuild scope lock.
    authority = (
        (
            await session.execute(
                sa.text("""
        SELECT tenant_name, environment, shard_key, subject_key, period_start,
               generation, policy_digest, cap_usd, status
        FROM funder_authorities WHERE subject_key=:subject AND period_start=:period FOR SHARE
    """),
                {"subject": fence.subject_key, "period": fence.period_start},
            )
        )
        .mappings()
        .one_or_none()
    )
    if authority is None or authority["status"] != "active" or authority["tenant_name"] != tenant_id:
        raise AuthorityUnavailable("Funder enrollment requires an active durable generation")
    if fence_from_row(authority) != fence:
        raise AuthorityUnavailable("Funder enrollment generation or policy changed")
    return _enrollment_ceiling(attempt, fence)


def _enrollment_ceiling(attempt: RowMapping, fence: FunderFence) -> Decimal:
    if attempt["budget_subject_key"] != fence.subject_key or attempt["budget_period_start"] != fence.period_start:
        raise ValueError("Funder enrollment differs from captured attempt identity")
    if attempt["phase"] not in {"pre_dispatch", "dispatchable"}:
        raise ValueError("Cannot enroll a terminal or uncertain attempt")
    ceiling = attempt["reserved_ceiling_usd"]
    if ceiling is None:
        raise ValueError("Funder enrollment requires an exact captured ceiling")
    usd_units(ceiling)
    return ceiling


async def _read_enrollment(session: Any, attempt_id: uuid.UUID) -> Any:
    stored = (
        (
            await session.execute(
                sa.text(
                    "SELECT generation, evidence_digest, ceiling_usd FROM funder_attempt_bindings WHERE attempt_id=:id"
                ),
                {"id": attempt_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if stored is None:
        raise AuthorityUnavailable("Attempt requires a committed funder enrollment")
    return stored


def _checked_enrollment(stored: Any, evidence: Any, ceiling: Decimal, fence: FunderFence) -> str:
    if (stored["generation"], stored["evidence_digest"], stored["ceiling_usd"]) != (
        fence.generation,
        evidence["evidence_digest"],
        ceiling,
    ):
        raise AuthorityUnavailable("Attempt enrollment belongs to a different generation or evidence")
    return evidence["evidence_digest"]


async def enroll_funder_attempt_in_session(
    session: Any, *, tenant_id: str, attempt_id: uuid.UUID, fence: FunderFence
) -> str:
    """Commit the immutable binding before Redis reserve; never dispatch permission."""
    attempt = await _lock_enrollment_attempt(session, tenant_id=tenant_id, attempt_id=attempt_id)
    return await enroll_locked_funder_attempt_in_session(session, attempt, fence)


async def enroll_locked_funder_attempt_in_session(session: Any, attempt: RowMapping, fence: FunderFence) -> str:
    """Enroll the attempt selected FOR UPDATE on this session's active transaction."""
    await _check_enrollment_authority(session, attempt, fence)
    return await bind_funder_attempt_in_session(session, attempt, fence)


async def bind_funder_attempt_in_session(session: Any, attempt: RowMapping, fence: FunderFence) -> str:
    """Bind a locked attempt after the caller validates and locks its current authority."""
    require_tenant(attempt["tenant_name"])
    ceiling = _enrollment_ceiling(attempt, fence)
    attempt_id = attempt["attempt_id"]
    inserted = await session.execute(
        sa.text("""
        INSERT INTO funder_attempt_bindings
            (attempt_id, subject_key, period_start, generation, evidence_digest, ceiling_usd)
        VALUES (:attempt, :subject, :period, :generation, :digest, :ceiling)
        ON CONFLICT(attempt_id) DO NOTHING
        RETURNING generation, evidence_digest, ceiling_usd
    """),
        {
            "attempt": attempt_id,
            "subject": fence.subject_key,
            "period": fence.period_start,
            "generation": fence.generation,
            "digest": attempt["evidence_digest"],
            "ceiling": ceiling,
        },
    )
    stored = inserted.mappings().one_or_none()
    if stored is None:
        # A replay must validate the committed existing binding. Keep this
        # separate from INSERT: its fresh READ COMMITTED snapshot sees a row
        # whose concurrent insert the conflict check may have waited for.
        stored = await _read_enrollment(session, attempt_id)
    return _checked_enrollment(stored, attempt, ceiling, fence)


async def verify_funder_enrollment_in_session(
    session: Any, *, tenant_id: str, attempt_id: uuid.UUID, fence: FunderFence
) -> str:
    """After Redis, recheck the existing binding and current authority without inserting."""
    attempt = await _lock_enrollment_attempt(session, tenant_id=tenant_id, attempt_id=attempt_id)
    ceiling = await _check_enrollment_authority(session, attempt, fence)
    stored = await _read_enrollment(session, attempt_id)
    return _checked_enrollment(stored, attempt, ceiling, fence)


async def append_funder_outcome_in_session(
    session: Any, *, attempt_id: uuid.UUID, phase: str, payload: dict[str, Any]
) -> None:
    """Same transaction as the validated attempt transition; no Redis I/O.

    Capture the measured execution total at budget-counter precision, rounding up
    by less than one counter unit. The full-precision receipt stays in the usage
    payload; delivery never recalculates a charge from a model catalog.
    """
    if phase not in {"settled", "rejected"}:
        return
    binding = (
        (
            await session.execute(
                sa.text("""
        SELECT b.attempt_id, a.tenant_name FROM funder_attempt_bindings b
        JOIN funder_authorities a USING(subject_key, period_start)
        WHERE b.attempt_id=:id FOR SHARE OF a
    """),
                {"id": attempt_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if binding is None:
        return
    require_tenant(binding["tenant_name"])
    if phase == "settled":
        event = LlmUsageOutboxPayload.decode(payload)
        if event.execution_charge is None or event.execution_charge.source == "estimated_ceiling":
            raise ValueError("Funder settlement requires measured execution charge")
        amount = exact_usd(event.execution_charge.total)
        usd_units(amount)
    else:
        amount = Decimal(0)
    digest = canonical_json_digest({"phase": phase, "payload": payload, "budget_charge_usd": str(amount)})
    # A late outcome names the expiry that already released this hold. The
    # transition writer holds the attempt row lock, which the expiry writer also
    # takes, so an expiry is either committed and linked here or absent.
    await session.execute(
        sa.text("""
        INSERT INTO funder_delivery_events
            (event_id, attempt_id, kind, transition_phase, previous_digest, outcome_digest, budget_charge_usd)
        VALUES (:id, :attempt, :kind, :phase,
            (SELECT outcome_digest FROM funder_delivery_events WHERE attempt_id=:attempt AND kind='expire'),
            :digest, :amount)
        ON CONFLICT(attempt_id, transition_phase) DO NOTHING
    """),
        {
            "id": uuid.uuid4(),
            "attempt": attempt_id,
            "kind": "settle" if phase == "settled" else "release",
            "phase": phase,
            "digest": digest,
            "amount": amount,
        },
    )


async def append_funder_adjustment_in_session(session: Any, adjustment: Any) -> None:
    """Link the existing signed USD correction to an absolute at-par charge.

    The binding lock serializes only corrections to the same attempt. The scope
    share lock makes cutoff capture wait for every earlier writer to commit.
    """
    binding = (
        (
            await session.execute(
                sa.text("""
        SELECT b.attempt_id, a.tenant_name FROM funder_attempt_bindings b
        JOIN llm_usage_events u ON u.provider_attempt_id=b.attempt_id
        JOIN funder_authorities a USING(subject_key, period_start)
        WHERE u.id=:usage FOR SHARE OF a FOR UPDATE OF b
    """),
                {"usage": uuid.UUID(adjustment.usage_event_id)},
            )
        )
        .mappings()
        .one_or_none()
    )
    if binding is None:
        return
    require_tenant(binding["tenant_name"])
    previous = (
        (
            await session.execute(
                sa.text("""
        SELECT outcome_digest, budget_charge_usd, kind FROM funder_delivery_events
        WHERE attempt_id=:id ORDER BY sequence DESC LIMIT 1
    """),
                {"id": binding["attempt_id"]},
            )
        )
        .mappings()
        .one()
    )
    if previous["kind"] == "release":
        raise ValueError("A no-spend release cannot receive a paid correction")
    # Recompute from exact ledger evidence, including the just-inserted
    # correction, rather than adding to a previously rounded counter value.
    effective_total = await session.scalar(
        sa.text("""
        SELECT u.total_cost_usd + COALESCE((
            SELECT sum(c.amount_usd) FROM llm_usage_adjustments c WHERE c.usage_event_id=u.id
        ), 0)
        FROM llm_usage_events u WHERE u.id=:usage
    """),
        {"usage": uuid.UUID(adjustment.usage_event_id)},
    )
    amount = exact_usd(effective_total)
    usd_units(amount)
    digest = canonical_json_digest(
        {
            "adjustment_digest": adjustment.digest,
            "previous_digest": previous["outcome_digest"],
            "budget_charge_usd": str(amount),
        }
    )
    await session.execute(
        sa.text("""
        INSERT INTO funder_delivery_events(event_id, attempt_id, kind, adjustment_key,
            previous_digest, outcome_digest, budget_charge_usd)
        VALUES (:id, :attempt, 'correct', :key, :previous, :digest, :amount)
    """),
        {
            "id": uuid.uuid4(),
            "attempt": binding["attempt_id"],
            "key": adjustment.adjustment_key,
            "previous": previous["outcome_digest"],
            "digest": digest,
            "amount": amount,
        },
    )


async def deliver_funder_events(
    sessions: SessionFactory,
    authority: FunderRedisAuthority,
    *,
    tenant_id: str,
    limit: int = MAX_BATCH,
    attempt_id: uuid.UUID | None = None,
) -> int:
    """At most 100 outcomes (funder, user and run), two short DB transactions.

    Claims expire after 30 seconds; lost replies retry with the same event identity.
    Only one predecessor per attempt is claimed, preventing correction reordering.
    No generic outbox row is ever claimed. ``attempt_id`` narrows the claim to
    one attempt so the request that committed its outcome can apply it at once;
    the scheduled lane remains the recovery owner for anything left unclaimed.
    An outcome that follows an expiry is applied as a correction of that expiry.
    """
    require_tenant(tenant_id)
    require_batch(limit)
    token = uuid.uuid4()
    async with bounded_session(sessions) as session:
        rows = await _claim_due_events(session, tenant_id=tenant_id, limit=limit, token=token, attempt_id=attempt_id)
        if not rows:
            return 0
        await session.commit()
    succeeded = []
    deadline = time.monotonic() + 20
    for row in rows:
        if time.monotonic() >= deadline:
            break
        fence = fence_from_row(row)
        try:
            await _apply_outcome_to_redis(authority, fence, row)
            succeeded.append(row["event_id"])
            logger.info(
                "Funder outcome applied to Redis; durable delivery acknowledgement follows",
                event="funder_redis_outcome_applied",
                data={
                    "tenant_id": tenant_id,
                    "attempt_id": str(row["attempt_id"]),
                    "event_id": str(row["event_id"]),
                    "generation": str(fence.generation),
                    "kind": row["kind"],
                    "budget_charge_usd": str(row["budget_charge_usd"]),
                    "user_accounted": has_individual_budget(row["principal_type"], row["user_id"]),
                    "run_accounted": row["run_id"] is not None,
                },
            )
        except AuthorityUnavailable as exc:
            # Preserve the immutable event and its reservation on any outage or
            # conflict. Operators see the retained backlog; never invent zero.
            logger.warning(
                "Funder delivery retained for retry",
                event="funder_redis_outcome_unavailable",
                data={"tenant": tenant_id, "event_id": str(row["event_id"]), "reason": str(exc)},
            )
    async with bounded_session(sessions) as session:
        acknowledged = await _acknowledge_deliveries(session, rows=rows, succeeded=succeeded, token=token)
        await session.commit()
    # RETURNING proves the claim/generation guard matched; commit proves durability.
    # Redis success alone (or merely a successful zero-row UPDATE) proves neither.
    for row in acknowledged:
        logger.info(
            "Funder delivery acknowledgement committed",
            event="funder_delivery_acknowledged",
            data={
                "tenant_id": tenant_id,
                "event_id": str(row["event_id"]),
                "attempt_id": str(row["attempt_id"]),
                "kind": row["kind"],
                "generation": str(row["delivered_generation"]),
            },
        )
    return len(succeeded)


async def _claim_due_events(
    session: Any, *, tenant_id: str, limit: int, token: uuid.UUID, attempt_id: uuid.UUID | None
) -> Sequence[RowMapping]:
    return (
        (
            await session.execute(
                skip_locked_claim("""
            WITH due AS (
                SELECT e.event_id FROM funder_delivery_events e
                JOIN funder_attempt_bindings b USING(attempt_id)
                JOIN funder_authorities a USING(subject_key, period_start)
                WHERE a.tenant_name=:tenant AND a.status='active'
                  AND e.delivered_generation IS NULL AND e.next_retry_at <= now()
                  AND e.sequence > a.replay_cutoff
                  AND (e.claim_until IS NULL OR e.claim_until <= now())
                  AND (CAST(:attempt AS uuid) IS NULL OR e.attempt_id=CAST(:attempt AS uuid))
                  AND NOT EXISTS (SELECT 1 FROM funder_delivery_events p WHERE p.attempt_id=e.attempt_id
                      AND p.sequence < e.sequence AND p.sequence > a.replay_cutoff
                      AND p.delivered_generation IS NULL)
                ORDER BY e.next_retry_at, e.sequence LIMIT :limit FOR UPDATE OF e SKIP LOCKED
            ), claimed AS (
                UPDATE funder_delivery_events e SET claim_token=:token, claim_until=now()+interval '30 seconds'
                FROM due WHERE e.event_id=due.event_id RETURNING e.*
            )
            SELECT e.event_id, e.attempt_id, e.kind, e.outcome_digest, e.previous_digest, e.budget_charge_usd,
                   b.evidence_digest, e.sequence,
                   p.evidence #>> '{dispatch_evidence,funding,user_id}' AS user_id,
                   p.evidence #>> '{dispatch_evidence,funding,principal_type}' AS principal_type,
                   p.evidence #>> '{dispatch_evidence,funding,run_budget,run_id}' AS run_id,
                   a.environment, a.shard_key, a.subject_key, a.period_start,
                   a.generation, a.policy_digest, a.cap_usd
            FROM claimed e JOIN funder_attempt_bindings b USING(attempt_id)
            JOIN provider_attempt_evidence p USING(attempt_id)
            JOIN funder_authorities a USING(subject_key, period_start) ORDER BY e.sequence
        """),
                {"tenant": tenant_id, "limit": limit, "token": token, "attempt": attempt_id},
            )
        )
        .mappings()
        .all()
    )


async def _apply_outcome_to_redis(authority: FunderRedisAuthority, fence: FunderFence, row: RowMapping) -> None:
    if row["previous_digest"] is not None:
        await authority.correct(
            fence,
            row["attempt_id"],
            row["event_id"],
            row["previous_digest"],
            row["outcome_digest"],
            row["budget_charge_usd"],
        )
    elif row["kind"] in {"settle", "expire"}:
        # An expiry settles the recorded estimate. A later receipt or
        # rejection corrects that amount by its predecessor digest.
        await authority.settle(
            fence, row["attempt_id"], row["evidence_digest"], row["outcome_digest"], row["budget_charge_usd"]
        )
    else:
        await authority.release(fence, row["attempt_id"], row["evidence_digest"], row["outcome_digest"])
    if has_individual_budget(row["principal_type"], row["user_id"]):
        if not row["user_id"]:
            raise AuthorityUnavailable("Human outcome lacks a verified user identity")
        await UserRedisCounter(authority.redis).outcome(
            UserCounter(fence.shard, fence.period_start, row["user_id"]),
            row["attempt_id"],
            row["evidence_digest"],
            row["sequence"],
            row["budget_charge_usd"],
        )
    if row["run_id"] is not None:
        await RunRedisCounter(authority.redis).outcome(
            RunCounter(fence.shard, row["run_id"]),
            row["attempt_id"],
            row["evidence_digest"],
            row["sequence"],
            row["budget_charge_usd"],
        )


async def _acknowledge_deliveries(
    session: Any, *, rows: Sequence[RowMapping], succeeded: list[Any], token: uuid.UUID
) -> list[RowMapping]:
    result = await session.execute(
        sa.text("""
            UPDATE funder_delivery_events e SET
                delivered_generation=CASE WHEN e.event_id=ANY(CAST(:success AS uuid[])) THEN a.generation ELSE NULL END,
                failures=CASE WHEN e.event_id=ANY(CAST(:success AS uuid[])) THEN e.failures ELSE e.failures+1 END,
                next_retry_at=now()+ make_interval(secs => LEAST(300, 5 * power(2, LEAST(e.failures, 6)))::int),
                claim_token=NULL, claim_until=NULL
            FROM funder_attempt_bindings b, funder_authorities a,
                 jsonb_to_recordset(CAST(:claims AS jsonb)) AS c(event_id uuid, generation uuid)
            WHERE e.attempt_id=b.attempt_id AND a.subject_key=b.subject_key AND a.period_start=b.period_start
              AND a.status='active' AND e.claim_token=:token
              AND e.event_id=c.event_id AND a.generation=c.generation
            RETURNING e.event_id, e.attempt_id, e.kind, e.delivered_generation
        """),
        {
            "success": succeeded,
            "token": token,
            "claims": json.dumps(
                [{"event_id": str(row["event_id"]), "generation": str(row["generation"])} for row in rows]
            ),
        },
    )
    return [row for row in result.mappings().all() if row["delivered_generation"] is not None]


async def recover_funder_reservations(sessions: SessionFactory, *, tenant_id: str, limit: int = MAX_BATCH) -> int:
    """Fence stale pre-dispatch owners and retain exposure for dispatches with unknown outcomes."""
    require_tenant(tenant_id)
    require_batch(limit)
    rejection = {"reason": "admission_expired_before_dispatch"}
    async with bounded_session(sessions) as session:
        result = await session.execute(
            skip_locked_claim("""
            WITH candidates AS (
                SELECT p.attempt_id, p.phase, b.subject_key, b.period_start FROM provider_attempt_evidence p
                JOIN funder_attempt_bindings b USING(attempt_id)
                WHERE p.tenant_name=:tenant AND p.phase IN ('pre_dispatch','dispatchable')
                  AND p.created_at < now()-make_interval(secs => :grace)
                ORDER BY p.created_at, p.attempt_id LIMIT :limit FOR UPDATE OF p SKIP LOCKED
            ), fenced AS (
                SELECT c.attempt_id, c.phase
                FROM candidates c JOIN funder_authorities a USING(subject_key, period_start)
                ORDER BY c.subject_key, c.period_start FOR SHARE OF a
            ), evidence AS (
                INSERT INTO provider_attempt_transitions(attempt_id, phase, payload)
                SELECT attempt_id, CASE phase WHEN 'pre_dispatch' THEN 'rejected' ELSE 'unknown' END,
                    CASE phase WHEN 'pre_dispatch' THEN CAST(:rejection AS jsonb)
                        ELSE '{"reason":"interrupted_dispatch_requires_outcome"}'::jsonb END
                FROM fenced RETURNING attempt_id, phase
            ), releases AS (
                INSERT INTO funder_delivery_events
                    (event_id, attempt_id, kind, transition_phase, outcome_digest, budget_charge_usd)
                SELECT gen_random_uuid(), attempt_id, 'release', 'rejected', :digest, 0
                FROM evidence WHERE phase='rejected'
            )
            UPDATE provider_attempt_evidence p SET phase=e.phase
            FROM evidence e WHERE p.attempt_id=e.attempt_id RETURNING p.attempt_id
        """),
            {
                "tenant": tenant_id,
                "limit": limit,
                "grace": STALE_AGE_SECONDS,
                "rejection": json.dumps(rejection),
                "digest": canonical_json_digest({"phase": "rejected", "payload": rejection, "budget_charge_usd": "0"}),
            },
        )
        count = len(result.all())
        await session.commit()
    return count


async def expire_unknown_holds(
    sessions: SessionFactory,
    *,
    tenant_id: str,
    hold_seconds: int,
    provider_batch_hold_seconds: int,
    limit: int = MAX_BATCH,
) -> int:
    require_tenant(tenant_id)
    require_batch(limit)
    for name, value in (("hold_seconds", hold_seconds), ("provider_batch_hold_seconds", provider_batch_hold_seconds)):
        if type(value) is not int or value < 1:
            raise ValueError(f"Unknown hold lifetime {name} must be a positive integer of seconds")
    async with bounded_session(sessions) as session:
        rows = (
            (
                await session.execute(
                    skip_locked_claim("""
            SELECT p.attempt_id, b.ceiling_usd, held.seconds AS hold_seconds
            FROM provider_attempt_evidence p
            JOIN funder_attempt_bindings b USING(attempt_id)
            CROSS JOIN LATERAL (
                SELECT CASE WHEN p.evidence->'dispatch_evidence'->>'operation' = 'provider_batch'
                    THEN CAST(:batch_hold AS integer) ELSE CAST(:hold AS integer) END AS seconds
            ) held
            WHERE p.tenant_name=:tenant AND p.phase='unknown'
              AND p.created_at < now()-make_interval(secs => held.seconds)
              AND NOT EXISTS (SELECT 1 FROM funder_delivery_events e WHERE e.attempt_id=p.attempt_id)
            ORDER BY p.created_at, p.attempt_id LIMIT :limit FOR UPDATE OF p SKIP LOCKED
        """),
                    {
                        "tenant": tenant_id,
                        "hold": hold_seconds,
                        "batch_hold": provider_batch_hold_seconds,
                        "limit": limit,
                    },
                )
            )
            .mappings()
            .all()
        )
        expired = []
        for row in rows:
            inserted = await session.execute(
                sa.text("""
                INSERT INTO funder_delivery_events
                    (event_id, attempt_id, kind, outcome_digest, budget_charge_usd, estimated_ceiling)
                VALUES (:id, :attempt, 'expire', :digest, :ceiling, true)
                ON CONFLICT (attempt_id) WHERE kind = 'expire' DO NOTHING
                RETURNING attempt_id
            """),
                {
                    "id": uuid.uuid4(),
                    "attempt": row["attempt_id"],
                    "ceiling": row["ceiling_usd"],
                    "digest": canonical_json_digest(
                        {
                            "kind": "expire",
                            "attempt_id": str(row["attempt_id"]),
                            "charge_source": "estimated_ceiling",
                            "ceiling_usd": str(row["ceiling_usd"]),
                            "hold_seconds": row["hold_seconds"],
                        }
                    ),
                },
            )
            if inserted.scalar_one_or_none() is not None:
                expired.append(row)
        await session.commit()
    for row in expired:
        logger.warning(
            "Unresolved provider charge estimated at the reserved ceiling",
            event="budget_hold_expired_charge_unresolved",
            data={
                "tenant_id": tenant_id,
                "attempt_id": str(row["attempt_id"]),
                "charge_source": "estimated_ceiling",
                "budget_charge_usd": str(row["ceiling_usd"]),
                "hold_seconds": row["hold_seconds"],
            },
        )
    return len(expired)
