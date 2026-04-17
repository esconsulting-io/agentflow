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
    """Verify the conversation exists within this tenant's database.

    Access is tenant-scoped (per-tenant DB connection); any authenticated
    tenant member holding the conversation id can load it. The `user_id`
    parameter is accepted for backward compatibility with existing callers
    but is ignored — owner + trigger-firer get their listings filtered via
    list_conversations, not via this gate.

    Args:
        conversation_id: Conversation ID to check
        user_id: Ignored; retained for backward compatibility

    Returns:
        True if the conversation exists in the tenant database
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
        user_id: Ignored; retained for backward compatibility

    Raises:
        HTTPException: If the conversation does not exist in this tenant
    """
    has_access = await verify_conversation_access(conversation_id, user_id)
    if not has_access:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")


# Backward-compatible class interface
class AccessControlService:
    """Service for verifying user access to resources within a tenant's database."""

    verify_conversation_access = staticmethod(verify_conversation_access)
    require_conversation_access = staticmethod(require_conversation_access)
