"""Tenant-local maintenance claims and completion, independent of Redis.

An interrupted claim is deliberately not stolen on a timer. A response or a
committed side effect may exist without a completion record; replay requires
reconciliation, not a guessed lease expiry. Provider accounting remains owned
by the existing dispatch-attempt/outbox lifecycle.
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, replace
import hashlib
import json
import logging
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import text

from framework.database.connection import get_async_session
from framework.utils.async_tasks import await_cancellation_safe

Operation = Literal["memory", "wiki"]
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MaintenanceClaim:
    conversation_id: str
    operation: Operation
    token: UUID
    structural_version: int
    after_seq: int
    through_seq: int
    user_id: str
    review_digest: str | None = None


current_maintenance_claim: ContextVar[MaintenanceClaim | None] = ContextVar("maintenance_claim", default=None)


def maintenance_usage_context(*, agent_id: str | None = None):
    from framework.observability.usage_context import LLMUsageContext

    claim = current_maintenance_claim.get()
    return LLMUsageContext(
        agent_id=agent_id,
        conversation_id=claim.conversation_id if claim else None,
        call_id=str(claim.token) if claim else None,
    )


async def claim_maintenance(conversation_id: str, user_id: str, operation: Operation) -> MaintenanceClaim | None:
    """Claim one operation in two bounded statements, without holding a pool slot during provider I/O."""
    token = uuid4()
    params = {"conversation": conversation_id, "user": user_id, "operation": operation, "token": token}
    claim: MaintenanceClaim | None = None
    try:
        async with get_async_session() as session:
            # No transcript scan/backfill at migration time. Pre-migration
            # conversations remain un-enrolled, with all source data intact.
            await session.execute(
                text("""
                INSERT INTO conversation_maintenance_progress (conversation_id, operation, structural_version)
                SELECT c.id, :operation, c.structural_version
                FROM conversations c CROSS JOIN conversation_maintenance_epoch e
                WHERE c.id = :conversation AND c.owner_user_id = :user AND c.is_active
                  AND c.scope_partition_key IS NULL AND c.created_at >= e.eligible_since
                ON CONFLICT (conversation_id, operation) DO NOTHING
            """),
                params,
            )
            result = await session.execute(
                text("""
                UPDATE conversation_maintenance_progress p
                SET claim_token = :token, claimed_through_seq = c.next_conversation_part_seq - 1,
                    structural_version = c.structural_version,
                    last_outcome = 'running', updated_at = now()
                FROM conversations c
                WHERE p.conversation_id = :conversation AND p.operation = :operation
                  AND c.id = p.conversation_id AND c.owner_user_id = :user AND c.is_active
                  AND c.scope_partition_key IS NULL
                  AND p.claim_token IS NULL AND c.next_conversation_part_seq - 1 > p.completed_seq
                RETURNING p.completed_seq, p.claimed_through_seq, p.structural_version
            """),
                params,
            )
            row = result.mappings().one_or_none()
            if row is not None:
                claim = MaintenanceClaim(
                    conversation_id,
                    operation,
                    token,
                    row["structural_version"],
                    row["completed_seq"],
                    row["claimed_through_seq"],
                    user_id,
                )
            await session.commit()
    except (asyncio.CancelledError, Exception):
        if claim is not None:
            try:
                await abandon_maintenance_safely(claim, outcome="claim_acquisition_interrupted")
            except (asyncio.CancelledError, Exception) as cleanup_error:  # noqa: BLE001 — preserve original failure
                logger.warning(
                    "Failed to release an interrupted maintenance claim",
                    extra={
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
    if not reviewed_parts or len(reviewed_parts) > 1000:
        raise ValueError("A maintenance review requires 1 through 1000 source rows")
    seq = reviewed_parts[-1].seq
    if not claim.after_seq < seq <= claim.through_seq:
        raise ValueError("Review must stay within the claimed sequence interval")
    digest = review_fingerprint(reviewed_parts)
    async with get_async_session() as session:
        result = await session.execute(
            text("""
            UPDATE conversation_maintenance_progress
            SET claimed_through_seq = :seq, review_digest = :digest
            WHERE conversation_id = :conversation AND operation = :operation
              AND claim_token = :token AND review_digest IS NULL
            RETURNING claim_token
        """),
            {
                "conversation": claim.conversation_id,
                "operation": claim.operation,
                "token": claim.token,
                "seq": seq,
                "digest": digest,
            },
        )
        if result.scalar_one_or_none() is None:
            raise RuntimeError("Maintenance claim no longer owns this review")
        await session.commit()
    return replace(claim, through_seq=seq, review_digest=digest)


async def abandon_maintenance(claim: MaintenanceClaim, *, outcome: str) -> bool:
    """Release a token-fenced claim only while provider dispatch is known not to have started."""
    async with get_async_session() as session:
        result = await session.execute(
            text("""
                UPDATE conversation_maintenance_progress
                SET claim_token = NULL, claimed_through_seq = NULL, review_digest = NULL,
                    last_outcome = :outcome, updated_at = now()
                WHERE conversation_id = :conversation AND operation = :operation
                  AND claim_token = :token
                RETURNING completed_seq
            """),
            {
                "conversation": claim.conversation_id,
                "operation": claim.operation,
                "token": claim.token,
                "outcome": outcome,
            },
        )
        released = result.scalar_one_or_none() is not None
        await session.commit()
    return released


async def abandon_maintenance_safely(claim: MaintenanceClaim, *, outcome: str) -> bool:
    """Finish token-fenced abandonment despite cancellation, leaving cancellation with the caller."""
    return await await_cancellation_safe(abandon_maintenance(claim, outcome=outcome))


async def has_claimable_maintenance(conversation_id: str, user_id: str) -> bool:
    """Return whether an enrolled operation has unclaimed source beyond its durable cursor."""
    async with get_async_session() as session:
        return bool(
            await session.scalar(
                text("""
                    SELECT EXISTS (
                        SELECT 1
                        FROM conversation_maintenance_progress p
                        JOIN conversations c ON c.id = p.conversation_id
                        WHERE p.conversation_id = :conversation
                          AND c.owner_user_id = :user AND c.is_active
                          AND c.scope_partition_key IS NULL
                          AND p.claim_token IS NULL
                          AND c.next_conversation_part_seq - 1 > p.completed_seq
                    )
                """),
                {"conversation": conversation_id, "user": user_id},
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
                ORDER BY seq LIMIT 1000
            """),
                {"id": claim.conversation_id, "after_seq": claim.after_seq, "through_seq": completed_seq},
            )
            if review_fingerprint([dict(row) for row in source.mappings()]) != claim.review_digest:
                return False
        result = await session.execute(
            text("""
                UPDATE conversation_maintenance_progress p
                SET completed_seq = COALESCE(:seq, p.completed_seq), claim_token = NULL,
                    claimed_through_seq = NULL, review_digest = NULL, last_outcome = :outcome, updated_at = now()
                FROM conversations c
                WHERE p.conversation_id = :conversation AND p.operation = :operation
                  AND p.claim_token = :token AND p.completed_seq = :after_seq
                  AND c.id = p.conversation_id AND c.owner_user_id = :user AND c.is_active
                  AND c.scope_partition_key IS NULL
                  AND p.review_digest IS NOT DISTINCT FROM :digest
                RETURNING p.completed_seq
            """),
            {
                "conversation": claim.conversation_id,
                "operation": claim.operation,
                "token": claim.token,
                "after_seq": claim.after_seq,
                "digest": claim.review_digest,
                "user": claim.user_id,
                "seq": completed_seq,
                "outcome": outcome,
            },
        )
        completed = result.scalar_one_or_none() is not None
        await session.commit()
    return completed
