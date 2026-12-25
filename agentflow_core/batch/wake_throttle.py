"""Bound interim child-to-parent fan-out before publishing another parent wake.

The semaphore protects this worker's execution capacity. The conversation budget
is PostgreSQL state reserved in the same transaction as the child message and
outbox intent, so a restart or Redis outage cannot multiply the allowance.
"""

from __future__ import annotations

import asyncio
from typing import Any

import sqlalchemy as sa

from agentflow_core.config.settings import settings
from agentflow_core.utils.loop_local import LoopLocal

_WAKE_COUNT_TTL_SECONDS = 960


def interim_wake_concurrency() -> int:
    return settings.INTERIM_WAKE_CONCURRENCY


def conversation_wake_budget() -> int:
    return settings.CONVERSATION_WAKE_BUDGET


# One permit pool per event loop, sized from settings when the loop first asks.
_interim_wake_semaphores: LoopLocal[asyncio.Semaphore] = LoopLocal(
    lambda: asyncio.Semaphore(interim_wake_concurrency())
)


def interim_wake_slot() -> asyncio.Semaphore:
    """Take a pod-local execution permit only after admitting the durable wake."""
    return _interim_wake_semaphores.get()


async def increment_conversation_wake_count_in_session(
    session: Any, *, conversation_id: str, chain_id: str = ""
) -> int:
    """Reserve in the publication transaction; the caller rolls back a refusal.

    An idle conversation starts a fresh burst after sixteen minutes. Successful
    publications extend the burst; rejected or rolled-back messages do not.
    """
    result = await session.execute(
        sa.text("""
            INSERT INTO conversation_wake_budgets(conversation_id,chain_id,wake_count,expires_at)
            VALUES(:conversation,:chain,1,clock_timestamp()+make_interval(secs=>:ttl))
            ON CONFLICT(conversation_id,chain_id) DO UPDATE
            SET wake_count=CASE WHEN conversation_wake_budgets.expires_at<=clock_timestamp()
                    THEN 1 ELSE conversation_wake_budgets.wake_count+1 END,
                expires_at=clock_timestamp()+make_interval(secs=>:ttl)
            RETURNING wake_count
        """),
        {"conversation": conversation_id, "chain": chain_id, "ttl": _WAKE_COUNT_TTL_SECONDS},
    )
    return result.scalar_one()
