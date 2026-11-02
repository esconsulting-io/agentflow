"""Root child-notice receipts and their seq-based consumption.

A receipt is the hidden root user part that carries a background completion or
a child message to the root agent. Its seq stays in the conversation's
``unconsumed_receipt_seqs`` until a root run that completes successfully had
that seq in its input history. Unconsumed receipts are pinned verbatim through
compaction, so delivery never depends on the summarizer.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

CHILD_NOTICE_RECEIPT_KEY = "child_notice_receipt"
UNCONSUMED_RECEIPT_SEQS_KEY = "unconsumed_receipt_seqs"


def is_root_receipt(*, part_type: str, parent_call_id: str | None, extra_metadata: Mapping[str, Any] | None) -> bool:
    return (
        part_type == "user"
        and parent_call_id is None
        and extra_metadata is not None
        and extra_metadata.get(CHILD_NOTICE_RECEIPT_KEY) is True
    )


def unconsumed_receipt_seqs(conversation_metadata: Mapping[str, Any]) -> frozenset[int]:
    """Read the pending set; conversations persisted before receipts have none."""
    raw = conversation_metadata.get(UNCONSUMED_RECEIPT_SEQS_KEY)
    if raw is None:
        return frozenset()
    if not isinstance(raw, list) or any(type(seq) is not int or seq < 0 for seq in raw):
        raise ValueError("unconsumed_receipt_seqs must be a list of non-negative integers")
    return frozenset(raw)


# Appends inside the receipt insert's own conversation UPDATE, so a receipt never
# exists without its pending entry.
REGISTER_RECEIPT_SQL = (
    "extra_metadata = jsonb_set(extra_metadata, '{" + UNCONSUMED_RECEIPT_SEQS_KEY + "}', "
    "COALESCE(extra_metadata->'"
    + UNCONSUMED_RECEIPT_SEQS_KEY
    + "', '[]'::jsonb) || to_jsonb(CAST(:receipt_seq AS int)))"
)


async def consume_receipts_in_session(session: AsyncSession, *, conversation_id: str, seqs: Iterable[int]) -> None:
    consumed = sorted(set(seqs))
    if not consumed:
        return
    await session.execute(
        sa.text(
            "UPDATE conversations SET extra_metadata = jsonb_set(extra_metadata, '{"
            + UNCONSUMED_RECEIPT_SEQS_KEY
            + "}', COALESCE((SELECT jsonb_agg(to_jsonb(seq) ORDER BY seq) FROM ("
            "SELECT CAST(value AS int) AS seq FROM jsonb_array_elements_text(extra_metadata->'"
            + UNCONSUMED_RECEIPT_SEQS_KEY
            + "')) AS pending WHERE seq <> ALL(CAST(:consumed AS int[]))), '[]'::jsonb)) "
            "WHERE id = :conversation_id AND extra_metadata ? '" + UNCONSUMED_RECEIPT_SEQS_KEY + "'"
        ),
        {"conversation_id": conversation_id, "consumed": consumed},
    )


def input_receipt_seqs(history: Iterable[dict[str, Any]], unconsumed: frozenset[int]) -> set[int]:
    from framework.agents.message_seq import message_seq

    return {seq for message in history if (seq := message_seq(message)) is not None and seq in unconsumed}


def turn_input_receipts() -> frozenset[int]:
    """The receipts the bound root turn's input history included."""
    from framework.services.conversation_root_turn_service import current_root_turn

    lease = current_root_turn()
    return frozenset(lease.input_receipt_seqs) if lease is not None else frozenset()


def note_turn_receipts_consumed(seqs: frozenset[int]) -> None:
    """Record on the bound lease that ``seqs`` were consumed by a committed settlement."""
    from framework.services.conversation_root_turn_service import current_root_turn

    lease = current_root_turn()
    if lease is None or not seqs:
        return
    lease.unconsumed_receipt_seqs -= seqs
    lease.input_receipt_seqs -= seqs


async def consume_turn_receipts() -> None:
    """Consume the bound turn's input receipts when it has no run row to finalize; call only on success."""
    from framework.database.connection import get_async_session
    from framework.services.conversation_root_turn_service import current_root_turn, fence_current_root_turn

    lease = current_root_turn()
    seqs = turn_input_receipts()
    if lease is None or not seqs:
        return
    conversation_id = lease.authority.conversation_id
    async with get_async_session() as session, session.begin():
        await fence_current_root_turn(session, conversation_id)
        await consume_receipts_in_session(session, conversation_id=conversation_id, seqs=seqs)
    note_turn_receipts_consumed(seqs)


def record_input_receipts(conversation_id: str | None, history: Iterable[dict[str, Any]]) -> None:
    """Note which unconsumed receipts reach the bound root turn's model input."""
    from framework.services.conversation_root_turn_service import current_root_turn

    lease = current_root_turn()
    if lease is None or conversation_id != lease.authority.conversation_id or not lease.unconsumed_receipt_seqs:
        return
    lease.input_receipt_seqs |= input_receipt_seqs(history, frozenset(lease.unconsumed_receipt_seqs))


def pinned_receipt_seqs(conversation_id: str | None) -> frozenset[int]:
    """Receipts the bound root turn must keep verbatim through compaction."""
    from framework.services.conversation_root_turn_service import current_root_turn

    lease = current_root_turn()
    if lease is None or conversation_id != lease.authority.conversation_id:
        return frozenset()
    return frozenset(lease.unconsumed_receipt_seqs)


__all__ = [
    "CHILD_NOTICE_RECEIPT_KEY",
    "REGISTER_RECEIPT_SQL",
    "UNCONSUMED_RECEIPT_SEQS_KEY",
    "consume_receipts_in_session",
    "consume_turn_receipts",
    "input_receipt_seqs",
    "is_root_receipt",
    "note_turn_receipts_consumed",
    "pinned_receipt_seqs",
    "record_input_receipts",
    "turn_input_receipts",
    "unconsumed_receipt_seqs",
]
