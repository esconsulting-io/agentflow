"""
Access control service for resource authorization.
"""
import asyncio
from typing import Any
from fastapi import HTTPException, status

from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class AccessControlService:
    """Service for verifying user access to resources within a tenant's database."""

    @staticmethod
    async def verify_conversation_access(conversation_id: str, user_id: str | None = None, raise_on_deny: bool = False) -> bool:
        """Verify user has access to conversation.
        
        Args:
            conversation_id: Conversation ID to check
            user_id: Optional Auth0 user ID for user-level filtering
            raise_on_deny: If True, raise HTTPException on access denied
            
        Returns:
            True if access is allowed
        """
        db = await get_database()
        has_access = await db.verify_conversation_access(conversation_id, user_id)
        if not has_access and raise_on_deny:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
        return has_access

    @staticmethod
    async def require_conversation_access(conversation_id: str, user_id: str | None = None) -> None:
        """Require conversation access or raise 404.
        
        Args:
            conversation_id: Conversation ID to check
            user_id: Optional Auth0 user ID for user-level filtering
            
        Raises:
            HTTPException: If access is denied
        """
        await AccessControlService.verify_conversation_access(
            conversation_id, user_id, raise_on_deny=True
        )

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
