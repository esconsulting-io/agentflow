"""
Access control service for resource authorization.
"""

from fastapi import HTTPException, status

from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


async def verify_conversation_access(
    conversation_id: str,
    user_id: str | None = None,
) -> bool:
    """Verify the caller can load a conversation in this tenant.

    - ``user_id`` provided → scope to conversation owner OR the workflow
      trigger actor stamped in metadata (``triggered_by_user_id``).
    - ``user_id`` omitted → existence-only check, for internal/system call
      sites (e.g. knowledge-base helpers that already have tenant scope).
    """
    normalized_conversation_id = conversation_id.strip()
    if not normalized_conversation_id:
        raise ValueError("conversation_id is required")

    db = await get_database()
    return await db.verify_conversation_access(normalized_conversation_id, user_id)


async def require_conversation_access(conversation_id: str, user_id: str | None = None) -> None:
    """Require conversation access or raise 404. See ``verify_conversation_access``
    for the user_id scoping semantics."""
    has_access = await verify_conversation_access(conversation_id, user_id)
    if not has_access:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
