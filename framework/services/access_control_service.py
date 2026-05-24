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
    *,
    required_access_level: str = "viewer",
) -> bool:
    """Verify tenant-local conversation access.

    With ``user_id`` this requires an active grant at ``required_access_level`` or better.
    Without ``user_id`` this only checks that the conversation row exists.
    """
    if not isinstance(conversation_id, str):
        raise ValueError("conversation_id must be a string")
    if not conversation_id:
        raise ValueError("conversation_id is required")
    if conversation_id != conversation_id.strip():
        raise ValueError("conversation_id cannot include leading or trailing whitespace")

    db = await get_database()
    return await db.verify_conversation_access(
        conversation_id,
        user_id,
        required_access_level=required_access_level,
    )


async def require_conversation_access(
    conversation_id: str,
    user_id: str | None = None,
    *,
    required_access_level: str = "viewer",
) -> None:
    """Require conversation access or raise 404."""
    has_access = await verify_conversation_access(
        conversation_id,
        user_id,
        required_access_level=required_access_level,
    )
    if not has_access:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
