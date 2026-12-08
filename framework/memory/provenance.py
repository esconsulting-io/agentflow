"""Authorize source references without exposing inaccessible conversation identifiers."""

from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import get_database
from framework.services.access_control_service import get_accessible_conversation_ids
from framework.utils.db_session import session_scope


async def accessible_memory_sources(
    user_id: str, source_ids: Sequence[str | None], *, session: AsyncSession | None = None
) -> set[str]:
    """One grant query for all distinct sources in a bounded recall or management page."""
    ids = sorted({source_id for source_id in source_ids if source_id is not None})
    if not ids:
        return set()
    db = await get_database()
    async with session_scope(db, session) as read_session:
        return await get_accessible_conversation_ids(ids, user_id, session=read_session)
