"""Tenant-local maintenance claims and completion, independent of Redis.

An interrupted claim is deliberately not stolen on a timer. A response or a
committed side effect may exist without a completion record; replay requires
reconciliation, not a guessed lease expiry. Provider accounting remains owned
by the existing dispatch-attempt/outbox lifecycle.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, replace
import hashlib
import json
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar, get_args
from uuid import UUID, uuid4

from sqlalchemy import text

from config import settings
from framework.database.connection import get_async_session
from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot, capture_current_runtime_scope_snapshot
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_gauge, safe_increment
from framework.utils.async_tasks import await_cancellation_safe
from framework.utils.background_retry import (
    BACKOFF_SECONDS_SQL as _BACKOFF_SECONDS_SQL,
    MAX_NO_PROGRESS_STREAK,
    NO_PROGRESS_BACKOFF_BASE_SECONDS,
    NO_PROGRESS_BACKOFF_CAP_SECONDS,
)

if TYPE_CHECKING:
    from framework.observability.usage_context import LLMUsageContext

Operation = Literal["memory", "wiki"]
logger = get_logger()
OPERATIONS: frozenset[str] = frozenset(get_args(Operation))
_OutcomeName = TypeVar("_OutcomeName", contravariant=True)

# One review covers at most this many source rows: the sleep-time fetch, the frozen review interval and the
# completion re-read all use this bound.
MAX_MAINTENANCE_REVIEW_PARTS = 1000

# Bounded no-progress policy. A repeatedly failing operation must back off and
# then stop rather than pay for the same failure on every conversation event.
# The sleep-time missing-pricing tenant block covers only the deterministic
# missing-embedding-price case; these bounds are generic and apply to any
# recurring failure.

# Outcomes that deliberately decline to advance the cursor without anything
# having failed. They neither reset nor advance the failure streak. Every other
# outcome counts as a failure, so an unrecognized recurring failure backs off
# instead of spinning.
#
# Cancellation belongs here. A graceful drain cancels in-flight maintenance on
# every rollout, and charging that to the failure budget would suspend healthy
# conversations after eight uneventful deploys. ``preparation_error`` and
# ``pricing_missing`` deliberately stay outside: those recur.
BENIGN_NO_PROGRESS_OUTCOMES: frozenset[str] = frozenset(
    {
        "insufficient_content",
        "no_parts",
        "paused",
        "skipped_disabled",
        "cancelled_before_dispatch",
        "claim_acquisition_interrupted",
    }
)

MemoryReviewOutcome = Literal[
    "updated",
    "unchanged",
    "skipped_suppressed",
    "skipped_disabled",
    "skipped_empty_response",
    "skipped_malformed",
    "skipped_invariant",
    "skipped_oversize",
]
WikiCurationOutcome = Literal[
    "wiki_updated",
    "wiki_unchanged",
    "wiki_skipped_low_confidence",
    "wiki_skipped_exists",
    "wiki_skipped_missing",
    "wiki_skipped_empty_response",
    "wiki_skipped_empty_content",
    "wiki_skipped_oversize",
    "wiki_skipped_malformed_patch",
    "wiki_skipped_patch_outside_excerpt",
    "wiki_skipped_ambiguous_patch",
    "wiki_skipped_oversize_patch",
    "wiki_skipped_oversize_page",
    "wiki_skipped_error",
]

# How a review outcome settles its claim:
# - ``applied``: the effect committed together with its application record; the cursor advances.
# - ``no_op``: a validated answer that changes nothing; its application record is written, then the cursor advances.
# - ``rejected``: the model's answer was refused before any write, or the one write transaction rolled back. The
#   claim is released with the no-progress accounting, so the slice is retried after the backoff and the operation
#   suspends after ``MAX_NO_PROGRESS_STREAK`` failures with this outcome as its ``last_outcome``.
# - ``disabled``: memory is turned off. Before provider dispatch the claim is released as benign; after dispatch it is
#   kept for reconciliation, so re-enabling memory cannot replay a paid call.
# - ``unresolved``: an error after provider dispatch where a committed effect cannot be ruled out; the claim is kept
#   for reconciliation.
ReviewDisposition = Literal["applied", "no_op", "rejected", "disabled", "unresolved"]

MEMORY_REVIEW_OUTCOMES: Mapping[str, ReviewDisposition] = MappingProxyType(
    {
        "updated": "applied",
        "unchanged": "no_op",
        "skipped_suppressed": "no_op",
        "skipped_disabled": "disabled",
        "skipped_empty_response": "rejected",
        "skipped_malformed": "rejected",
        "skipped_invariant": "rejected",
        "skipped_oversize": "rejected",
    }
)
# Every curator answer that was validated and deliberately changes nothing completes its slice; only an error after
# provider dispatch stays for reconciliation.
WIKI_CURATION_OUTCOMES: Mapping[str, ReviewDisposition] = MappingProxyType(
    {
        "wiki_updated": "applied",
        "wiki_unchanged": "no_op",
        "wiki_skipped_low_confidence": "no_op",
        "wiki_skipped_exists": "no_op",
        "wiki_skipped_missing": "no_op",
        "wiki_skipped_empty_response": "no_op",
        "wiki_skipped_empty_content": "no_op",
        "wiki_skipped_oversize": "no_op",
        "wiki_skipped_malformed_patch": "no_op",
        "wiki_skipped_patch_outside_excerpt": "no_op",
        "wiki_skipped_ambiguous_patch": "no_op",
        "wiki_skipped_oversize_patch": "no_op",
        "wiki_skipped_oversize_page": "no_op",
        "wiki_skipped_error": "unresolved",
    }
)
if set(MEMORY_REVIEW_OUTCOMES) != set(get_args(MemoryReviewOutcome)) or set(WIKI_CURATION_OUTCOMES) != set(
    get_args(WikiCurationOutcome)
):
    raise RuntimeError("every review outcome needs exactly one disposition")

_OPERATION_REVIEW_OUTCOMES: dict[Operation, Mapping[str, ReviewDisposition]] = {
    "memory": MEMORY_REVIEW_OUTCOMES,
    "wiki": WIKI_CURATION_OUTCOMES,
}
REVIEW_OUTCOMES: Mapping[Operation, Mapping[str, ReviewDisposition]] = MappingProxyType(_OPERATION_REVIEW_OUTCOMES)

# Outcomes whose application record proves the slice was handled: the review dispositions that advance the cursor,
# plus the content-free slice retired without a review.
_OPERATION_APPLICATION_OUTCOMES: dict[Operation, frozenset[str]] = {
    operation: frozenset(
        {"insufficient_content", *(name for name, kind in outcomes.items() if kind in ("applied", "no_op"))}
    )
    for operation, outcomes in REVIEW_OUTCOMES.items()
}
APPLICATION_OUTCOMES: Mapping[Operation, frozenset[str]] = MappingProxyType(_OPERATION_APPLICATION_OUTCOMES)


class OutcomeRecorder(Protocol[_OutcomeName]):
    """Records one named review outcome: ``outcome(name, level=..., scope_tag=..., **fields)``."""

    def __call__(
        self, name: _OutcomeName, /, *, level: int = ..., scope_tag: str | None = ..., **fields: Any
    ) -> None: ...


# Number of reconciliation passes that must observe one claim without resolving
# it before it is reported as stuck. This counts observations, never elapsed
# time, and it authorizes no action: a stuck claim stays exactly as claimed.
STUCK_CLAIM_OBSERVATIONS = 3

# Every statement that puts a claim down — completion, abandonment, and
# reconciliation's release — applies the same no-progress accounting, so the
# three cannot drift. Requires the update target to be aliased ``p``.
_NO_PROGRESS_ACCOUNTING_SQL = (
    """
                    reconcile_attempts = 0,
                    failure_streak = CASE
                        WHEN CAST(:advanced AS boolean) THEN 0
                        WHEN CAST(:benign AS boolean) THEN p.failure_streak
                        ELSE p.failure_streak + 1 END,
                    retry_not_before = CASE
                        WHEN CAST(:advanced AS boolean) THEN NULL
                        WHEN CAST(:benign AS boolean) THEN p.retry_not_before
                        ELSE now() + ("""
    + _BACKOFF_SECONDS_SQL
    + """ * interval '1 second') END"""
)


def _no_progress_params(*, outcome: str, advanced: bool) -> dict[str, Any]:
    return {
        "advanced": advanced,
        "benign": outcome in BENIGN_NO_PROGRESS_OUTCOMES,
        "backoff_base": NO_PROGRESS_BACKOFF_BASE_SECONDS,
        "backoff_cap": NO_PROGRESS_BACKOFF_CAP_SECONDS,
    }


@dataclass(frozen=True, kw_only=True)
class MaintenanceClaim:
    conversation_id: str
    operation: Operation
    token: UUID
    after_seq: int
    through_seq: int
    user_id: str
    review_digest: str | None = None
    scope_partition_key: str | None = None


current_maintenance_claim: ContextVar[MaintenanceClaim | None] = ContextVar("maintenance_claim", default=None)

# The one definition of "this enrolled operation has unclaimed work": no claim
# is held and a live, top-level persisted part exists beyond the durable cursor,
# on a conversation that is active and either physically partitioned under the
# enabled policy or has no selected scope path in the legacy namespace.
# The existence check deliberately does not use the block-reserved conversation
# sequence counter: unused reservations are not work and must not keep an idle
# conversation pending forever. Every site that decides whether maintenance
# is pending -- the claim UPDATE, the post-run wake-up check, and the recovery
# scan -- composes this one string over the aliases ``p``
# (conversation_maintenance_progress) and ``c`` (conversations), so the three
# cannot drift into different notions of pending. Owner scoping is deliberately
# excluded: a claim and a wake-up bind one user, the scan accepts any owned
# conversation, and that is the only axis on which the three legitimately differ.
_CLAIMABLE_WORK = (
    "c.is_active AND ("
    ":scoped_maintenance_enabled OR (c.scope_partition_key IS NULL AND ("
    "p.runtime_scope_snapshot IS NULL OR p.runtime_scope_snapshot = 'null'::jsonb "
    "OR p.runtime_scope_snapshot->'runtime_scope_path' = '[]'::jsonb"
    "))"
    ") "
    "AND p.runtime_scope_snapshot_recorded IS TRUE "
    "AND p.claim_token IS NULL "
    "AND EXISTS ("
    "SELECT 1 FROM conversation_parts pending_part "
    "WHERE pending_part.conversation_id = p.conversation_id "
    "AND pending_part.seq > p.completed_seq "
    "AND pending_part.parent_call_id IS NULL "
    "AND pending_part.replaced_at IS NULL "
    "AND (pending_part.status IS NULL OR pending_part.status != 'pending_reflection')"
    ") "
    "AND p.failure_streak < :max_streak "
    "AND (p.retry_not_before IS NULL OR p.retry_not_before <= now())"
)


def _claimable_params() -> dict[str, Any]:
    # Scoped work is admitted only after operators activate session-atomic partitioning.
    return {
        "max_streak": MAX_NO_PROGRESS_STREAK,
        "scoped_maintenance_enabled": settings.RUNTIME_SCOPE_PARTITIONING_ENABLED,
    }


def maintenance_usage_context(*, agent_id: str | None = None) -> LLMUsageContext:
    """Usage context for a maintenance provider call, keyed to the current claim's conversation and token."""
    from framework.observability.usage_context import LLMUsageContext

    claim = current_maintenance_claim.get()
    return LLMUsageContext(
        agent_id=agent_id,
        conversation_id=claim.conversation_id if claim else None,
        call_id=str(claim.token) if claim else None,
    )


async def claim_maintenance(
    conversation_id: str,
    user_id: str,
    operation: Operation,
    *,
    allow_fresh_owner_activity: bool = False,
) -> MaintenanceClaim | None:
    """Claim one operation in two bounded statements, without holding a pool slot during provider I/O."""
    current_scope_partition_key = None
    if allow_fresh_owner_activity:
        from framework.execution.runtime_partition import current_runtime_scope_partition

        # The scheduling boundary sets this only for a fresh, matching human
        # request. The async worker runs under an internal proxy principal by
        # the time it reaches this claim.
        current_scope_partition_key = current_runtime_scope_partition()
    token = uuid4()
    runtime_scope_snapshot = capture_current_runtime_scope_snapshot()
    runtime_scope_snapshot_payload = (
        json.dumps(runtime_scope_snapshot.to_payload()) if runtime_scope_snapshot is not None else "null"
    )
    params = {
        "conversation": conversation_id,
        "user": user_id,
        "operation": operation,
        "token": token,
        "runtime_scope_snapshot": runtime_scope_snapshot_payload,
        "allow_fresh_owner_activity": allow_fresh_owner_activity,
        "current_scope_partition_key": current_scope_partition_key,
        **_claimable_params(),
    }
    claim: MaintenanceClaim | None = None
    try:
        async with get_async_session() as session:
            # No transcript scan/backfill at migration time. A conversation enrolls
            # on its next activity, at the epoch boundary: the cursor starts one
            # below the first part that started at or after ``eligible_since``, so
            # back-transcript is never reviewed and nothing created after the epoch
            # is silently declared processed. ``MIN(seq) FILTER (...)`` — not
            # ``MAX(seq) WHERE started_at < eligible_since`` — because part
            # sequences are block-reserved and ``started_at`` is caller-supplied, so
            # sequence order and start order can diverge; taking the prefix below
            # the first post-epoch row is the only form that keeps the invariant.
            # ``NOT EXISTS`` is scoped by ``operation``, so the bounded per-conversation
            # part scan runs on the one claim that enrolls each operation — twice per
            # conversation, once for memory and once for wiki. Every later claim is a
            # primary-key probe.
            await session.execute(
                text("""
                INSERT INTO conversation_maintenance_progress
                    (conversation_id, operation, completed_seq,
                     runtime_scope_snapshot, runtime_scope_snapshot_recorded)
                SELECT c.id, :operation, (
                    SELECT COALESCE(
                        MIN(part.seq) FILTER (WHERE part.started_at >= e.eligible_since) - 1,
                        MAX(part.seq),
                        -1
                    )
                    FROM conversation_parts part WHERE part.conversation_id = c.id
                ), CAST(:runtime_scope_snapshot AS jsonb), true
                FROM conversations c CROSS JOIN conversation_maintenance_epoch e
                WHERE c.id = :conversation AND c.owner_user_id = :user AND c.is_active
                  AND (:scoped_maintenance_enabled OR c.scope_partition_key IS NULL)
                  AND (NOT :allow_fresh_owner_activity OR
                       c.scope_partition_key IS NOT DISTINCT FROM :current_scope_partition_key)
                  AND (
                      NOT EXISTS (
                          SELECT 1 FROM conversation_maintenance_progress enrolled
                          WHERE enrolled.conversation_id = c.id AND enrolled.operation = :operation
                      )
                      OR (
                          :allow_fresh_owner_activity
                          AND EXISTS (
                              SELECT 1 FROM conversation_maintenance_progress refresh
                              WHERE refresh.conversation_id = c.id AND refresh.operation = :operation
                                AND refresh.claim_token IS NULL
                                AND (
                                    refresh.runtime_scope_snapshot_recorded IS FALSE
                                    OR refresh.runtime_scope_snapshot IS DISTINCT FROM
                                       CAST(:runtime_scope_snapshot AS jsonb)
                                )
                          )
                      )
                  )
                ON CONFLICT (conversation_id, operation) DO UPDATE
                SET completed_seq = CASE
                        WHEN conversation_maintenance_progress.runtime_scope_snapshot_recorded IS FALSE
                        THEN EXCLUDED.completed_seq
                        ELSE conversation_maintenance_progress.completed_seq
                    END,
                    claimed_through_seq = CASE
                        WHEN conversation_maintenance_progress.runtime_scope_snapshot_recorded IS FALSE
                        THEN NULL
                        ELSE conversation_maintenance_progress.claimed_through_seq
                    END,
                    claim_scope_partition_key = CASE
                        WHEN conversation_maintenance_progress.runtime_scope_snapshot_recorded IS FALSE
                        THEN NULL
                        ELSE conversation_maintenance_progress.claim_scope_partition_key
                    END,
                    runtime_scope_snapshot = EXCLUDED.runtime_scope_snapshot,
                    runtime_scope_snapshot_recorded = true,
                    updated_at = now()
                WHERE :allow_fresh_owner_activity
                  AND conversation_maintenance_progress.claim_token IS NULL
                  AND (
                      conversation_maintenance_progress.runtime_scope_snapshot_recorded IS FALSE
                      OR conversation_maintenance_progress.runtime_scope_snapshot IS DISTINCT FROM
                         EXCLUDED.runtime_scope_snapshot
                  )
            """),
                params,
            )
            result = await session.execute(
                text(f"""
                UPDATE conversation_maintenance_progress p
                SET claim_token = :token, claimed_through_seq = c.next_conversation_part_seq - 1,
                    claim_scope_partition_key = c.scope_partition_key,
                    runtime_scope_snapshot = CAST(:runtime_scope_snapshot AS jsonb),
                    runtime_scope_snapshot_recorded = true,
                    last_outcome = 'running', updated_at = now()
                FROM conversations c
                WHERE p.conversation_id = :conversation AND p.operation = :operation
                  AND c.id = p.conversation_id AND c.owner_user_id = :user
                  AND (NOT :allow_fresh_owner_activity OR
                       c.scope_partition_key IS NOT DISTINCT FROM :current_scope_partition_key)
                  AND p.runtime_scope_snapshot_recorded IS TRUE
                  AND p.runtime_scope_snapshot IS NOT DISTINCT FROM CAST(:runtime_scope_snapshot AS jsonb)
                  AND {_CLAIMABLE_WORK}
                RETURNING p.completed_seq, p.claimed_through_seq, p.claim_scope_partition_key
            """),
                params,
            )
            row = result.mappings().one_or_none()
            if row is not None:
                claim = MaintenanceClaim(
                    conversation_id=conversation_id,
                    operation=operation,
                    token=token,
                    after_seq=row["completed_seq"],
                    through_seq=row["claimed_through_seq"],
                    user_id=user_id,
                    scope_partition_key=row["claim_scope_partition_key"],
                )
            await session.commit()
    except (asyncio.CancelledError, Exception):
        if claim is not None:
            try:
                await abandon_maintenance_safely(claim, outcome="claim_acquisition_interrupted")
            except (asyncio.CancelledError, Exception) as cleanup_error:  # noqa: BLE001 — preserve original failure
                logger.warning(
                    "Failed to release an interrupted maintenance claim",
                    event="sleep_time.maintenance_claim_release_failed",
                    data={
                        "conversation_id": claim.conversation_id,
                        "operation": claim.operation,
                        "claim_token": str(claim.token),
                        "cleanup_error": repr(cleanup_error),
                    },
                )
        raise
    return claim


def review_fingerprint(parts: list[Any]) -> str:
    """Identity of the bounded source rows, without retaining their contents."""

    def value(part, key):
        item = part[key] if isinstance(part, dict) else getattr(part, key)
        return item.isoformat() if hasattr(item, "isoformat") else item

    keys = ("id", "seq", "part_type", "content", "status", "started_at")
    payload = [[value(part, key) for key in keys] for part in parts]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


async def prepare_maintenance(claim: MaintenanceClaim, *, reviewed_parts: list[Any]) -> MaintenanceClaim:
    """Freeze the exact reviewed interval before provider dispatch."""
    if not reviewed_parts or len(reviewed_parts) > MAX_MAINTENANCE_REVIEW_PARTS:
        raise ValueError(f"A maintenance review requires 1 through {MAX_MAINTENANCE_REVIEW_PARTS} source rows")
    seq = reviewed_parts[-1].seq
    if not claim.after_seq < seq <= claim.through_seq:
        raise ValueError("Review must stay within the claimed sequence interval")
    digest = review_fingerprint(reviewed_parts)
    async with get_async_session() as session:
        result = await session.execute(
            text("""
            UPDATE conversation_maintenance_progress p
            SET claimed_through_seq = :seq, review_digest = :digest
            FROM conversations c
            WHERE p.conversation_id = :conversation AND p.operation = :operation
              AND p.claim_token = :token AND p.review_digest IS NULL
              AND p.claim_scope_partition_key IS NOT DISTINCT FROM :scope_partition
              AND c.id = p.conversation_id AND c.owner_user_id = :user AND c.is_active
              AND c.scope_partition_key IS NOT DISTINCT FROM :scope_partition
            RETURNING p.claim_token
        """),
            {
                "conversation": claim.conversation_id,
                "operation": claim.operation,
                "token": claim.token,
                "seq": seq,
                "digest": digest,
                "scope_partition": claim.scope_partition_key,
                "user": claim.user_id,
            },
        )
        if result.scalar_one_or_none() is None:
            raise RuntimeError("Maintenance claim no longer owns this review")
        await session.commit()
    return replace(claim, through_seq=seq, review_digest=digest)


async def abandon_maintenance(claim: MaintenanceClaim, *, outcome: str) -> bool:
    """Release a token-fenced claim only while provider dispatch is known not to have started.

    Abandonment moves no cursor, so it carries the same no-progress accounting a
    non-completing ``finish_maintenance`` does. Without it the pre-dispatch
    release paths would let a deterministic preparation failure re-claim and
    re-fail on every conversation event, which is the exact spin the streak and
    backoff exist to stop.
    """
    async with get_async_session() as session:
        result = await session.execute(
            text(
                """
                UPDATE conversation_maintenance_progress p
                SET claim_token = NULL, claimed_through_seq = NULL, review_digest = NULL,
                    claim_scope_partition_key = NULL, application_outcome = NULL,
                    last_outcome = :outcome, updated_at = now(),"""
                + _NO_PROGRESS_ACCOUNTING_SQL
                + """
                WHERE p.conversation_id = :conversation AND p.operation = :operation
                  AND p.claim_token = :token
                  AND p.claim_scope_partition_key IS NOT DISTINCT FROM :scope_partition
                RETURNING p.completed_seq
            """
            ),
            {
                "conversation": claim.conversation_id,
                "operation": claim.operation,
                "token": claim.token,
                "outcome": outcome,
                "scope_partition": claim.scope_partition_key,
                **_no_progress_params(outcome=outcome, advanced=False),
            },
        )
        released = result.scalar_one_or_none() is not None
        await session.commit()
    return released


async def abandon_maintenance_safely(claim: MaintenanceClaim, *, outcome: str) -> bool:
    """Finish token-fenced abandonment despite cancellation, leaving cancellation with the caller."""
    return await await_cancellation_safe(abandon_maintenance(claim, outcome=outcome))


async def has_claimable_maintenance(conversation_id: str, user_id: str) -> bool:
    """Return whether an enrolled operation has unclaimed source beyond its durable cursor.

    One conversation's answer to the question ``select_pending_maintenance``
    asks of the whole tenant, over the same ``_CLAIMABLE_WORK`` predicate,
    including the no-progress suspension and backoff bounds.
    """
    async with get_async_session() as session:
        return bool(
            await session.scalar(
                text(f"""
                    SELECT EXISTS (
                        SELECT 1
                        FROM conversation_maintenance_progress p
                        JOIN conversations c ON c.id = p.conversation_id
                        WHERE p.conversation_id = :conversation AND c.owner_user_id = :user
                          AND {_CLAIMABLE_WORK}
                    )
                """),
                {"conversation": conversation_id, "user": user_id, **_claimable_params()},
            )
        )


async def finish_maintenance(claim: MaintenanceClaim, *, completed_seq: int | None, outcome: str) -> bool:
    """Fence completion by claim token, original cursor and exact source revision.

    None releases a known non-completed/no-write attempt. Exceptions and crashes
    must not call this: their claim remains visible for explicit reconciliation.
    """
    if completed_seq is not None and not claim.after_seq < completed_seq <= claim.through_seq:
        raise ValueError("Completion must cover only the claimed sequence interval")
    async with get_async_session() as session:
        if completed_seq is not None:
            if claim.review_digest is None or completed_seq != claim.through_seq:
                raise ValueError("Completion requires the frozen reviewed interval")
            # Serialize with source writers only for this short completion
            # transaction, never while waiting for a model or applying effects.
            await session.execute(
                text("SELECT id FROM conversations WHERE id = :id FOR UPDATE"), {"id": claim.conversation_id}
            )
            source = await session.execute(
                text("""
                SELECT id, seq, part_type, content, status, started_at
                FROM conversation_parts
                WHERE conversation_id = :id AND parent_call_id IS NULL AND replaced_at IS NULL
                  AND seq > :after_seq AND seq <= :through_seq
                ORDER BY seq LIMIT :limit
            """),
                {
                    "id": claim.conversation_id,
                    "after_seq": claim.after_seq,
                    "through_seq": completed_seq,
                    "limit": MAX_MAINTENANCE_REVIEW_PARTS,
                },
            )
            if review_fingerprint([dict(row) for row in source.mappings()]) != claim.review_digest:
                return False
        result = await session.execute(
            text(
                """
                UPDATE conversation_maintenance_progress p
                SET completed_seq = COALESCE(:seq, p.completed_seq), claim_token = NULL,
                    claimed_through_seq = NULL, review_digest = NULL, application_outcome = NULL,
                    claim_scope_partition_key = NULL,
                    last_outcome = :outcome, updated_at = now(),"""
                + _NO_PROGRESS_ACCOUNTING_SQL
                + """
                FROM conversations c
                WHERE p.conversation_id = :conversation AND p.operation = :operation
                  AND p.claim_token = :token AND p.completed_seq = :after_seq
                  AND c.id = p.conversation_id AND c.owner_user_id = :user AND c.is_active
                  AND c.scope_partition_key IS NOT DISTINCT FROM :scope_partition
                  AND p.claim_scope_partition_key IS NOT DISTINCT FROM :scope_partition
                  AND p.review_digest IS NOT DISTINCT FROM :digest
                RETURNING p.completed_seq
            """
            ),
            {
                "conversation": claim.conversation_id,
                "operation": claim.operation,
                "token": claim.token,
                "after_seq": claim.after_seq,
                "digest": claim.review_digest,
                "user": claim.user_id,
                "seq": completed_seq,
                "outcome": outcome,
                "scope_partition": claim.scope_partition_key,
                **_no_progress_params(outcome=outcome, advanced=completed_seq is not None),
            },
        )
        completed = result.scalar_one_or_none() is not None
        await session.commit()
    return completed


async def _execute_application_record(session: Any, claim: MaintenanceClaim, *, outcome: str) -> bool:
    """Write the token- and digest-fenced application marker in ``session``; return whether the fence held."""
    if claim.review_digest is None:
        raise ValueError("Application evidence requires the frozen reviewed interval")
    if outcome not in APPLICATION_OUTCOMES[claim.operation]:
        raise ValueError(f"Unsupported {claim.operation} application outcome: {outcome!r}")
    result = await session.execute(
        text("""
            WITH live_conversation AS (
                SELECT id FROM conversations
                WHERE id = :conversation AND owner_user_id = :user AND is_active
                  AND scope_partition_key IS NOT DISTINCT FROM :scope_partition
                FOR SHARE
            )
            UPDATE conversation_maintenance_progress p
            SET application_outcome = :outcome
            FROM live_conversation c
            WHERE p.conversation_id = :conversation AND p.operation = :operation
              AND c.id = p.conversation_id
              AND p.claim_token = :token AND p.completed_seq = :after_seq
              AND p.claimed_through_seq = :through_seq AND p.review_digest = :digest
              AND p.claim_scope_partition_key IS NOT DISTINCT FROM :scope_partition
              AND (p.application_outcome IS NULL OR p.application_outcome = :outcome)
            RETURNING p.claim_token
        """),
        {
            "conversation": claim.conversation_id,
            "operation": claim.operation,
            "token": claim.token,
            "after_seq": claim.after_seq,
            "through_seq": claim.through_seq,
            "digest": claim.review_digest,
            "outcome": outcome,
            "scope_partition": claim.scope_partition_key,
            "user": claim.user_id,
        },
    )
    return result.scalar_one_or_none() is not None


async def record_maintenance_application(claim: MaintenanceClaim, *, outcome: str) -> bool:
    """Retain proof that this claim's effect or validated no-op returned.

    This marker is deliberately separate from cursor completion. If the owner
    dies after an effect commits, reconciliation may advance only when this
    token- and digest-fenced record committed first. A missing marker never
    authorizes redispatch or completion.
    """
    async with get_async_session() as session:
        recorded = await _execute_application_record(session, claim, outcome=outcome)
        await session.commit()
    return recorded


async def record_maintenance_application_in_session(session: Any, claim: MaintenanceClaim, *, outcome: str) -> None:
    """Atomically retain application proof in the caller's effect transaction."""
    if not await _execute_application_record(session, claim, outcome=outcome):
        raise RuntimeError("Maintenance application lost its claim fence")


# --------------------------------------------------------------------------
# Evidence-based reconciliation of interrupted claims
#
# A parked claim is resolved only from recorded facts, never from a guessed
# lease expiry.
#
# The sleep-time operation runner tracks provider dispatch in a per-claim
# ``provider_dispatched`` flag fed by the litellm and embedder callbacks,
# and ``abandon_maintenance`` releases the exact token whenever a known failure
# or a cancellation arrives while that flag is still false — including after
# the review digest was frozen. That flag is authoritative and deliberately not
# durable: it lives in the running coroutine and dies with it. Reconciliation
# therefore cannot read it, and must decide from what the progress row and the
# attempt lifecycle actually retain.
#
# Durable state supports exactly two actions:
#
# 1. ``review_digest`` is written only by ``prepare_maintenance``, in its own
#    committed statement, strictly before the first provider dispatch. A live
#    claim token over a NULL digest therefore still proves that *that token* has
#    not dispatched — ``abandon_maintenance`` clears token and digest in one
#    statement, so a release cannot leave a live token behind a NULL digest.
#    Every non-crash route out of this state releases in-process and eagerly.
#    What survives to be parked is the residue — a process killed between the
#    claim commit and the freeze commit, or one whose own abandonment could not
#    reach the database. That residue is otherwise permanent, because there is
#    no lease expiry.
#
# 2. ``application_outcome`` is written only after a memory/Wiki effect or a
#    validated no-op returns, fenced by the claim token and frozen digest. It
#    proves application, so reconciliation may complete without replaying the
#    provider call or effect.
#
# A frozen digest proves nothing either way, and reading it as a hint of spend
# would be wrong. A parked claim holding a digest may have died after the freeze
# but before dispatch — a state the running process would itself have released —
# or it may have dispatched and then died. Durable state cannot separate those,
# so both stay claimed unless application evidence resolves them. Reconciliation is
# deliberately more conservative than the in-process release for exactly this
# reason: the in-process path knows the dispatch flag, and this one does not.
#
# Everything else stays claimed. In particular an attempt still in
# ``pre_dispatch``/``dispatchable``/``unknown`` carries no ``call_id`` at all
# (``dispatch_evidence`` never captures one), and the stale-dispatch reaper
# settles such an attempt with ``call_id = NULL``. Those cases are genuinely
# uncorrelatable and are reported, not guessed at.
#
# No wall clock is consulted for any decision. Correctness against a still-live
# owner comes from the same token fence the in-process paths use: every write below
# re-checks the exact token, and the release also re-checks that the digest is
# still NULL, so a freeze that commits between read and write wins the race and
# the release becomes a no-op.
# --------------------------------------------------------------------------

ClaimDisposition = Literal["release_undispatched", "complete_applied", "unresolved"]

_TERMINAL_ATTEMPT_PHASES = ("settled", "rejected")


@dataclass(frozen=True)
class ParkedClaim:
    """One interrupted claim, read exactly as the progress table records it."""

    conversation_id: str
    operation: Operation
    token: UUID
    completed_seq: int
    claimed_through_seq: int
    review_digest: str | None
    application_outcome: str | None
    reconcile_attempts: int
    user_id: str | None
    scope_partition_key: str | None = None

    def to_claim(self) -> MaintenanceClaim:
        if self.user_id is None:
            raise ValueError("A parked claim without a conversation owner cannot be completed")
        return MaintenanceClaim(
            conversation_id=self.conversation_id,
            operation=self.operation,
            token=self.token,
            after_seq=self.completed_seq,
            through_seq=self.claimed_through_seq,
            user_id=self.user_id,
            review_digest=self.review_digest,
            scope_partition_key=self.scope_partition_key,
        )


@dataclass(frozen=True)
class ClaimEvidence:
    """Terminal provider-attempt outcomes correlated to one claim token."""

    settled: int = 0
    rejected: int = 0
    foreign_conversation: bool = False


@dataclass(frozen=True)
class StuckClaim:
    conversation_id: str
    operation: Operation
    token: UUID
    reconcile_attempts: int
    settled_attempts: int
    rejected_attempts: int


@dataclass(frozen=True)
class MaintenanceReconciliation:
    scanned: int = 0
    released_undispatched: int = 0
    completed_applied: int = 0
    completion_rejected: int = 0
    completion_deferred: int = 0
    unresolved: int = 0
    suspended_operations: int = 0
    stuck: tuple[StuckClaim, ...] = ()

    def to_result(self) -> dict[str, int]:
        return {
            "scanned": self.scanned,
            "released_undispatched": self.released_undispatched,
            "completed_applied": self.completed_applied,
            "completion_rejected": self.completion_rejected,
            "completion_deferred": self.completion_deferred,
            "unresolved": self.unresolved,
            "suspended_operations": self.suspended_operations,
            "stuck": len(self.stuck),
        }


def classify_parked_claim(claim: ParkedClaim, evidence: ClaimEvidence) -> ClaimDisposition:
    """Decide one claim from recorded facts alone.

    ``release_undispatched`` requires positive proof that no provider call was
    dispatched. ``complete_applied`` requires positive proof that the effect or
    validated no-op returned. Provider settlement alone proves neither, so it
    never advances the cursor.
    """
    if claim.application_outcome is not None:
        if claim.review_digest is None or claim.application_outcome not in APPLICATION_OUTCOMES[claim.operation]:
            return "unresolved"
        return "complete_applied"
    if evidence.foreign_conversation:
        # Evidence carrying another conversation's identity breaks the
        # assumption that the token names this review. Do not act on it.
        return "unresolved"
    if claim.review_digest is None:
        if evidence.settled or evidence.rejected:
            # A dispatch cannot precede the freeze that commits before it, so
            # this pairing means the ordering it rests on no longer holds.
            # Keep the claim and let the stuck report surface the contradiction.
            return "unresolved"
        return "release_undispatched"
    # A rejected-only token is deliberately not released. One logical call can
    # arm several attempts (litellm retries append ":retry:<n>" to the usage
    # event key) and a sibling attempt left in ``unknown`` carries no call_id,
    # so "every terminal outcome was a no-spend rejection" cannot be shown to
    # mean "every attempt was".
    return "unresolved"


async def load_parked_claims(*, limit: int) -> list[ParkedClaim]:
    """Read the least-observed interrupted claims in one bounded statement.

    Ordering by ``reconcile_attempts`` first, and only then by park time, is
    what keeps a bounded batch useful. ``record_unresolved_claims`` deliberately
    leaves ``updated_at`` alone, because it is operator-facing evidence of when
    a claim was parked; ordering by it alone would let permanently
    uncorrelatable claims — the expected steady state once the stale-dispatch
    reaper settles an abandoned attempt with ``call_id = NULL`` — hold the head
    of every pass forever and starve claims parked later, including the cheap
    ``release_undispatched`` case. This counts observations, not elapsed time,
    and still authorizes nothing: order of inspection is not a takeover rule.
    """
    if limit < 1:
        raise ValueError("A reconciliation batch must read at least one claim")
    async with get_async_session() as session:
        result = await session.execute(
            text("""
                SELECT p.conversation_id, p.operation, p.claim_token, p.completed_seq,
                       p.claimed_through_seq, p.review_digest, p.application_outcome,
                       p.reconcile_attempts, c.owner_user_id, p.claim_scope_partition_key
                FROM conversation_maintenance_progress p
                JOIN conversations c ON c.id = p.conversation_id
                WHERE p.claim_token IS NOT NULL
                ORDER BY p.reconcile_attempts, p.updated_at, p.conversation_id, p.operation
                LIMIT :limit
            """),
            {"limit": limit},
        )
        rows = result.mappings().all()
    claims = []
    for row in rows:
        operation = row["operation"]
        if operation not in OPERATIONS:
            raise ValueError(f"Maintenance progress holds an unsupported operation: {operation!r}")
        claims.append(
            ParkedClaim(
                conversation_id=str(row["conversation_id"]),
                operation=operation,
                token=row["claim_token"],
                completed_seq=int(row["completed_seq"]),
                claimed_through_seq=int(row["claimed_through_seq"]),
                review_digest=row["review_digest"],
                application_outcome=row["application_outcome"],
                reconcile_attempts=int(row["reconcile_attempts"]),
                user_id=str(row["owner_user_id"]) if row["owner_user_id"] is not None else None,
                scope_partition_key=row["claim_scope_partition_key"],
            )
        )
    return claims


async def load_claim_evidence(claims: list[ParkedClaim]) -> dict[UUID, ClaimEvidence]:
    """Correlate terminal provider outcomes to claim tokens in one statement.

    Reads the retained attempt lifecycle; it does not create or infer any
    accounting fact of its own.
    """
    if not claims:
        return {}
    conversation_by_token = {claim.token: claim.conversation_id for claim in claims}
    async with get_async_session() as session:
        result = await session.execute(
            text("""
                SELECT t.payload->>'call_id' AS call_id, t.payload->>'conversation_id' AS conversation_id,
                       t.phase AS phase, count(*) AS attempts
                FROM provider_attempt_transitions t
                WHERE t.phase = ANY(CAST(:phases AS text[]))
                  AND t.payload->>'call_id' IS NOT NULL
                  AND t.payload->>'call_id' = ANY(CAST(:tokens AS text[]))
                GROUP BY 1, 2, 3
            """),
            {
                "phases": list(_TERMINAL_ATTEMPT_PHASES),
                "tokens": [str(token) for token in conversation_by_token],
            },
        )
        rows = result.mappings().all()
    evidence: dict[UUID, ClaimEvidence] = {}
    for row in rows:
        token = UUID(row["call_id"])
        current = evidence.get(token, ClaimEvidence())
        attempts = int(row["attempts"])
        if row["conversation_id"] != conversation_by_token[token]:
            evidence[token] = replace(current, foreign_conversation=True)
            continue
        if row["phase"] == "settled":
            evidence[token] = replace(current, settled=current.settled + attempts)
        else:
            evidence[token] = replace(current, rejected=current.rejected + attempts)
    return evidence


async def release_undispatched_claims(claims: list[ParkedClaim]) -> int:
    """Release pre-freeze crash residue in one token- and digest-fenced statement.

    This is narrow on purpose. The in-process ``abandon_maintenance`` paths
    already release every claim whose owner is alive to notice — cancellation, a
    preparation error, missing pricing, an interrupted acquisition — so what can
    still be parked here is only what no running coroutine could hand back: a
    process killed between the claim commit and the freeze commit, or one whose
    own abandonment could not reach the database. Absent a lease expiry, which
    this design refuses, nothing else ever frees those rows.

    Re-checking ``review_digest IS NULL`` inside the update is what makes it
    safe against a still-running owner: if that owner's freeze commits first
    the release matches nothing, and if the release commits first the freeze
    (which requires the same token and a NULL digest) fails before dispatch.

    A release is not a completion, so it takes the same no-progress accounting
    every other put-down does. A conversation that reliably kills its worker
    before the freeze backs off rather than retrying on every event.
    """
    if not claims:
        return 0
    async with get_async_session() as session:
        result = await session.execute(
            text(
                """
                UPDATE conversation_maintenance_progress p
                SET claim_token = NULL, claimed_through_seq = NULL, review_digest = NULL,
                    claim_scope_partition_key = NULL, application_outcome = NULL,
                    last_outcome = 'reconciled_undispatched', updated_at = now(),"""
                + _NO_PROGRESS_ACCOUNTING_SQL
                + """
                FROM unnest(CAST(:conversations AS text[]), CAST(:operations AS text[]), CAST(:tokens AS uuid[]),
                            CAST(:scope_partitions AS text[]))
                     AS parked(conversation_id, operation, token, scope_partition_key)
                WHERE p.conversation_id = parked.conversation_id AND p.operation = parked.operation
                  AND p.claim_token = parked.token AND p.review_digest IS NULL
                  AND p.claim_scope_partition_key IS NOT DISTINCT FROM parked.scope_partition_key
                RETURNING p.conversation_id
            """
            ),
            {
                "conversations": [claim.conversation_id for claim in claims],
                "operations": [claim.operation for claim in claims],
                "tokens": [claim.token for claim in claims],
                "scope_partitions": [claim.scope_partition_key for claim in claims],
                **_no_progress_params(outcome="reconciled_undispatched", advanced=False),
            },
        )
        released = len(result.fetchall())
        await session.commit()
    return released


async def record_unresolved_claims(claims: list[ParkedClaim]) -> None:
    """Count one more unresolved observation per still-claimed row."""
    if not claims:
        return
    async with get_async_session() as session:
        await session.execute(
            text("""
                UPDATE conversation_maintenance_progress p
                SET reconcile_attempts = p.reconcile_attempts + 1
                FROM unnest(CAST(:conversations AS text[]), CAST(:operations AS text[]), CAST(:tokens AS uuid[]),
                            CAST(:scope_partitions AS text[]))
                     AS parked(conversation_id, operation, token, scope_partition_key)
                WHERE p.conversation_id = parked.conversation_id AND p.operation = parked.operation
                  AND p.claim_token = parked.token
                  AND p.claim_scope_partition_key IS NOT DISTINCT FROM parked.scope_partition_key
            """),
            {
                "conversations": [claim.conversation_id for claim in claims],
                "operations": [claim.operation for claim in claims],
                "tokens": [claim.token for claim in claims],
                "scope_partitions": [claim.scope_partition_key for claim in claims],
            },
        )
        await session.commit()


async def count_suspended_operations() -> int:
    """Count operations the no-progress bound has stopped admitting.

    This runs on every pass, including the early return when nothing is parked,
    over a table that grows with every enrolled conversation. The partial index
    ``maintenance_failure_streak_idx`` (``WHERE failure_streak > 0``) keeps it
    off the whole table; its predicate deliberately does not encode
    ``MAX_NO_PROGRESS_STREAK``, so changing that constant cannot invalidate it.
    """
    async with get_async_session() as session:
        result = await session.execute(
            text("""
                SELECT count(*) FROM conversation_maintenance_progress
                WHERE claim_token IS NULL AND failure_streak >= :max_streak
            """),
            {"max_streak": MAX_NO_PROGRESS_STREAK},
        )
        return int(result.scalar_one())


async def reconcile_maintenance_claims(
    tenant_id: str, *, batch_limit: int = 100, completion_limit: int = 25
) -> MaintenanceReconciliation:
    """Resolve interrupted claims from recorded evidence, or report them stuck.

    One pass costs at most ``5 + 3C`` statements, where ``C`` is capped by
    ``completion_limit`` — independent of how many claims are parked overall,
    because ``batch_limit`` caps the rows read. No database connection is held
    across any other work, and no provider or network call is made at all.
    """
    if completion_limit < 0:
        raise ValueError("A reconciliation pass cannot complete a negative number of claims")
    claims = await load_parked_claims(limit=batch_limit)
    if not claims:
        # A suspended operation is a standing condition worth reporting even
        # when nothing is currently claimed.
        empty = MaintenanceReconciliation(suspended_operations=await count_suspended_operations())
        _emit_reconciliation_observability(tenant_id, empty)
        return empty
    evidence = await load_claim_evidence(claims)

    dispositions: dict[ClaimDisposition, list[ParkedClaim]] = {
        "release_undispatched": [],
        "complete_applied": [],
        "unresolved": [],
    }
    for claim in claims:
        dispositions[classify_parked_claim(claim, evidence.get(claim.token, ClaimEvidence()))].append(claim)

    released = await release_undispatched_claims(dispositions["release_undispatched"])
    # A release that matched nothing lost the fence to its still-running owner,
    # which has now frozen its review. Leave those rows for the next pass.
    unresolved = list(dispositions["unresolved"])
    completed = rejected = 0
    completable = dispositions["complete_applied"]
    for claim in completable[:completion_limit]:
        if claim.application_outcome is None:
            raise RuntimeError("A complete_applied disposition requires a recorded application outcome")
        # A conversation without an owner cannot form a completable claim; it is reported as rejected.
        done = claim.user_id is not None and await finish_maintenance(
            claim.to_claim(), completed_seq=claim.claimed_through_seq, outcome=claim.application_outcome
        )
        if done:
            completed += 1
        else:
            rejected += 1
            unresolved.append(claim)

    await record_unresolved_claims(unresolved)
    stuck = tuple(
        StuckClaim(
            conversation_id=claim.conversation_id,
            operation=claim.operation,
            token=claim.token,
            reconcile_attempts=claim.reconcile_attempts + 1,
            settled_attempts=evidence.get(claim.token, ClaimEvidence()).settled,
            rejected_attempts=evidence.get(claim.token, ClaimEvidence()).rejected,
        )
        for claim in unresolved
        if claim.reconcile_attempts + 1 >= STUCK_CLAIM_OBSERVATIONS
    )
    report = MaintenanceReconciliation(
        scanned=len(claims),
        released_undispatched=released,
        completed_applied=completed,
        completion_rejected=rejected,
        completion_deferred=max(len(completable) - completion_limit, 0),
        unresolved=len(unresolved),
        suspended_operations=await count_suspended_operations(),
        stuck=stuck,
    )
    _emit_reconciliation_observability(tenant_id, report)
    return report


def _emit_reconciliation_observability(tenant_id: str, report: MaintenanceReconciliation) -> None:
    """Make an unresolvable claim visible instead of silently parked forever."""
    tenant_tag = [f"tenant:{tenant_id}"]
    for disposition, count in (
        ("released_undispatched", report.released_undispatched),
        ("completed_applied", report.completed_applied),
        ("completion_rejected", report.completion_rejected),
        ("unresolved", report.unresolved),
    ):
        if count:
            safe_increment(
                "sleep_time_maintenance_reconciliation",
                tags=[f"disposition:{disposition}", *tenant_tag],
            )
    safe_gauge("sleep_time_maintenance.unresolved_claims", report.unresolved, tags=tenant_tag)
    safe_gauge("sleep_time_maintenance.stuck_claims", len(report.stuck), tags=tenant_tag)
    safe_gauge("sleep_time_maintenance.suspended_operations", report.suspended_operations, tags=tenant_tag)

    for claim in report.stuck:
        safe_increment(
            "sleep_time_maintenance_stuck_claim",
            tags=[f"operation:{claim.operation}", *tenant_tag],
        )
        logger.warning(
            f"Maintenance claim for {claim.operation} on conversation {claim.conversation_id} "
            f"remains unresolvable after {claim.reconcile_attempts} reconciliation passes",
            event="sleep_time.maintenance_claim_stuck",
            data={
                "tenant_id": tenant_id,
                "conversation_id": claim.conversation_id,
                "operation": claim.operation,
                "claim_token": str(claim.token),
                "reconcile_attempts": claim.reconcile_attempts,
                "settled_attempts": claim.settled_attempts,
                "rejected_attempts": claim.rejected_attempts,
            },
        )


@dataclass(frozen=True)
class PendingMaintenance:
    """One settled conversation with at least one enrolled operation behind its transcript."""

    conversation_id: str
    user_id: str
    agent_id: str | None
    runtime_scope_snapshot: RuntimeScopeSnapshot | None = None


async def select_pending_maintenance(*, settle_delay_seconds: int, limit: int) -> list[PendingMaintenance]:
    """Return settled conversations that actually have unclaimed maintenance work, one row per conversation.

    Pending is ``_CLAIMABLE_WORK``: the same predicate ``claim_maintenance``
    fences its UPDATE with and ``has_claimable_maintenance`` probes one
    conversation with, so the scan cannot offer a conversation the claim would
    refuse. A claimed row is reconciliation's business: it is skipped here and
    never stolen. That predicate admits a partitioned conversation only while
    ``RUNTIME_SCOPE_PARTITIONING_ENABLED`` is on; with it off, the scan offers
    unpartitioned conversations whose recorded snapshot selects no scope path.

    Selection is driven by ``conversation_maintenance_progress`` so an
    un-enrolled conversation cannot consume a scan slot. Each conversation is
    offered once, under the runtime scope snapshot of its least recently
    attempted claimable operation, because a recovery claim must match that
    operation's recorded snapshot. Conversations are ordered by that attempt
    time, and every claim or release stamps ``updated_at``, so an attempted
    conversation rotates to the back of the queue instead of monopolising each
    tick. This is one statement whose result is capped at ``limit`` regardless
    of how many conversations the tenant has.
    """
    async with get_async_session() as session:
        result = await session.execute(
            text(f"""
                SELECT conversation_id, owner_user_id, agent_id, runtime_scope_snapshot
                FROM (
                    SELECT DISTINCT ON (c.id)
                        c.id AS conversation_id, c.owner_user_id, c.agent_id, p.runtime_scope_snapshot,
                        p.updated_at AS attempted_at
                    FROM conversation_maintenance_progress p
                    JOIN conversations c ON c.id = p.conversation_id
                    WHERE c.owner_user_id IS NOT NULL
                      AND {_CLAIMABLE_WORK}
                      AND c.updated_at <= now() - (:delay * interval '1 second')
                    ORDER BY c.id, p.updated_at ASC, p.operation ASC
                ) pending
                ORDER BY attempted_at ASC, conversation_id ASC
                LIMIT :limit
            """),
            {"delay": settle_delay_seconds, "limit": limit, **_claimable_params()},
        )
        rows = result.mappings().all()
    return [
        PendingMaintenance(
            conversation_id=str(row["conversation_id"]),
            user_id=str(row["owner_user_id"]),
            agent_id=str(row["agent_id"]) if row["agent_id"] is not None else None,
            runtime_scope_snapshot=RuntimeScopeSnapshot.from_payload(row["runtime_scope_snapshot"]),
        )
        for row in rows
    ]
