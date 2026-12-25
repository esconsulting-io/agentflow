"""SQL and metadata shared by child-notice receipt writers and run finalizers."""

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
            "UPDATE conversations SET extra_metadata = jsonb_set(extra_metadata, '{"  # noqa: S608  # QRY-5[module-constant]: only the module constant UNCONSUMED_RECEIPT_SEQS_KEY is interpolated
            + UNCONSUMED_RECEIPT_SEQS_KEY
            + "}', COALESCE((SELECT jsonb_agg(to_jsonb(seq) ORDER BY seq) FROM ("
            "SELECT CAST(value AS int) AS seq FROM jsonb_array_elements_text(extra_metadata->'"
            + UNCONSUMED_RECEIPT_SEQS_KEY
            + "')) AS pending WHERE seq <> ALL(CAST(:consumed AS int[]))), '[]'::jsonb)) "
            "WHERE id = :conversation_id AND extra_metadata ? '" + UNCONSUMED_RECEIPT_SEQS_KEY + "'"
        ),
        {"conversation_id": conversation_id, "consumed": consumed},
    )
