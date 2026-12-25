"""Current statuses of chosen conversation parts, read to confirm a cancellation settled."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def read_part_statuses(
    session: AsyncSession, *, conversation_id: str, root_call_id: str, part_ids: list[str]
) -> dict[str, str]:
    """``{part id: status}`` of the listed parts under one root call of a conversation; missing parts are absent."""
    rows = await session.execute(
        text(
            "SELECT id, status FROM conversation_parts WHERE conversation_id=:conversation_id "
            "AND root_call_id=:root_call_id AND id = ANY(:ids)"
        ),
        {
            "conversation_id": conversation_id,
            "root_call_id": root_call_id,
            "ids": part_ids,
        },
    )
    return {row.id: row.status for row in rows}
