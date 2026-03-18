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
    """Verify user has access to conversation.

    Args:
        conversation_id: Conversation ID to check
        user_id: Optional Auth0 user ID for user-level filtering

    Returns:
        True if access is allowed
    """
    normalized_conversation_id = conversation_id.strip()
    if not normalized_conversation_id:
        raise ValueError("conversation_id is required")

    db = await get_database()
    return await db.verify_conversation_access(normalized_conversation_id, user_id)


async def require_conversation_access(conversation_id: str, user_id: str | None = None) -> None:
    """Require conversation access or raise 404.

    Args:
        conversation_id: Conversation ID to check
        user_id: Optional Auth0 user ID for user-level filtering

    Raises:
        HTTPException: If access is denied
    """
    has_access = await verify_conversation_access(conversation_id, user_id)
    if not has_access:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")


# Backward-compatible class interface
class AccessControlService:
    """Service for verifying user access to resources within a tenant's database."""

    verify_conversation_access = staticmethod(verify_conversation_access)
    require_conversation_access = staticmethod(require_conversation_access)
