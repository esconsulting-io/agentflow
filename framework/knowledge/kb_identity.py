"""Serialize lifecycle changes and recovery for one knowledge base."""

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession


async def lock_kb_identity(session: AsyncSession, kb_id: str) -> None:
    if str(UUID(kb_id)) != kb_id:
        raise ValueError("KB lifecycle identity requires a canonical UUID")
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"), {"identity": f"kb-storage:{kb_id}"}
    )
