"""
Access control service for resource authorization.
"""
import asyncio
from fastapi import HTTPException, status

from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class AccessControlService:
    """Service for verifying user access to resources within a tenant's database."""

    @staticmethod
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

    @staticmethod
    async def require_conversation_access(conversation_id: str, user_id: str | None = None) -> None:
        """Require conversation access or raise 404.
        
        Args:
            conversation_id: Conversation ID to check
            user_id: Optional Auth0 user ID for user-level filtering
            
        Raises:
            HTTPException: If access is denied
        """
        has_access = await AccessControlService.verify_conversation_access(conversation_id, user_id)
        if not has_access:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")

    @staticmethod
    async def filter_accessible_conversations(
        conversation_ids: list[str],
        user_id: str | None = None
    ) -> list[str]:
        """
        Filter a list of conversation IDs to only those accessible by user.
        
        Note: In database-per-tenant architecture, all conversations in the
        database belong to the tenant. This filters by user if provided.
        
        Args:
            conversation_ids: List of conversation IDs to check
            user_id: Optional Auth0 user ID for user-level filtering
            
        Returns:
            List of accessible conversation IDs
        """
        if not conversation_ids:
            return []

        sem = asyncio.Semaphore(20)

        async def check_one(conv_id: str) -> tuple[str, bool]:
            async with sem:
                ok = await AccessControlService.verify_conversation_access(
                    conv_id, user_id
                )
                return conv_id, ok

        results = await asyncio.gather(*(check_one(cid) for cid in conversation_ids))
        return [cid for cid, ok in results if ok]


# Convenience function for endpoints
async def require_conversation_access(
    conversation_id: str,
    user_id: str | None = None
) -> None:
    """Require conversation access or raise 404.
    """
    await AccessControlService.require_conversation_access(conversation_id, user_id)
