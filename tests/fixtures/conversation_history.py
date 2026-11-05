"""Persisted business-history seeds for reader and regeneration contracts."""

from framework.database.base import ConversationPartData
from framework.database.connection import get_async_session
from framework.database.migration_models import ConversationPart


async def insert_historical_conversation_parts(*parts: ConversationPartData) -> None:
    """Insert pre-existing transcript rows, without manufacturing writer authority.

    Reader fixtures may represent completed turns predating current writer
    admission. This is not a live producer: tests of generated persistence must
    use actual admitted runs/claims and the guarded service write paths.
    """
    async with get_async_session() as session, session.begin():
        session.add_all(ConversationPart(**part.model_dump()) for part in parts)
