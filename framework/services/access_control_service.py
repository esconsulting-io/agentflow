"""
Access Control Service for multi-tenant resource authorization.

Provides centralized access control checks for conversations, knowledge bases,
and other tenant-scoped resources.
"""

from typing import Any
from fastapi import HTTPException, status

from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class AccessControlService:
    """Service for verifying tenant/user access to resources."""

    @staticmethod
    async def verify_conversation_access(
        conversation_id: str, 
        tenant_id: str, 
        user_id: str | None = None,
        raise_on_deny: bool = False
    ) -> bool:
        """
        Verify user/tenant has access to conversation.
        
        Args:
            conversation_id: Conversation UUID
            tenant_id: Tenant UUID
            user_id: Optional user UUID for user-level filtering
            raise_on_deny: If True, raises HTTPException instead of returning False
            
        Returns:
            True if access is allowed, False otherwise
            
        Raises:
            HTTPException: If raise_on_deny=True and access is denied
        """
        db = await get_database()
        has_access = await db.verify_conversation_access(conversation_id, tenant_id, user_id)
        
        if not has_access and raise_on_deny:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Conversation not found"  # Don't reveal it exists in another tenant
            )
        
        return has_access

    @staticmethod
    async def verify_kb_access(
        kb_id: str, 
        tenant_id: str,
        raise_on_deny: bool = False
    ) -> bool:
        """
        Verify tenant has access to knowledge base (public or owned).
        
        Args:
            kb_id: Knowledge base UUID
            tenant_id: Tenant UUID
            raise_on_deny: If True, raises HTTPException instead of returning False
            
        Returns:
            True if access is allowed (public KB or tenant-owned), False otherwise
            
        Raises:
            HTTPException: If raise_on_deny=True and access is denied
        """
        db = await get_database()
        has_access = await db.verify_kb_access(kb_id, tenant_id)
        
        if not has_access and raise_on_deny:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Knowledge base not found"  # Don't reveal it exists in another tenant
            )
        
        return has_access

    @staticmethod
    async def require_conversation_access(
        conversation_id: str, 
        tenant_id: str, 
        user_id: str | None = None
    ) -> None:
        """
        Require conversation access or raise 404.
        
        Convenience method that always raises on deny.
        
        Args:
            conversation_id: Conversation UUID
            tenant_id: Tenant UUID
            user_id: Optional user UUID
            
        Raises:
            HTTPException: If access is denied
        """
        await AccessControlService.verify_conversation_access(
            conversation_id, tenant_id, user_id, raise_on_deny=True
        )

    @staticmethod
    async def require_kb_access(kb_id: str, tenant_id: str) -> None:
        """
        Require KB access or raise 404.
        
        Convenience method that always raises on deny.
        
        Args:
            kb_id: Knowledge base UUID
            tenant_id: Tenant UUID
            
        Raises:
            HTTPException: If access is denied
        """
        await AccessControlService.verify_kb_access(
            kb_id, tenant_id, raise_on_deny=True
        )

    @staticmethod
    async def filter_accessible_conversations(
        conversation_ids: list[str],
        tenant_id: str,
        user_id: str | None = None
    ) -> list[str]:
        """
        Filter a list of conversation IDs to only those accessible by tenant/user.
        
        Args:
            conversation_ids: List of conversation UUIDs to check
            tenant_id: Tenant UUID
            user_id: Optional user UUID
            
        Returns:
            List of accessible conversation IDs
        """
        accessible = []
        for conv_id in conversation_ids:
            if await AccessControlService.verify_conversation_access(conv_id, tenant_id, user_id):
                accessible.append(conv_id)
        return accessible

    @staticmethod
    async def filter_accessible_kbs(
        kb_ids: list[str],
        tenant_id: str
    ) -> list[str]:
        """
        Filter a list of KB IDs to only those accessible by tenant.
        
        Args:
            kb_ids: List of KB UUIDs to check
            tenant_id: Tenant UUID
            
        Returns:
            List of accessible KB IDs
        """
        accessible = []
        for kb_id in kb_ids:
            if await AccessControlService.verify_kb_access(kb_id, tenant_id):
                accessible.append(kb_id)
        return accessible


# Convenience function for endpoints
async def require_conversation_access(
    conversation_id: str,
    tenant_id: str,
    user_id: str | None = None
) -> None:
    """Require conversation access or raise 404 (shorthand)."""
    await AccessControlService.require_conversation_access(conversation_id, tenant_id, user_id)


async def require_kb_access(kb_id: str, tenant_id: str) -> None:
    """Require KB access or raise 404 (shorthand)."""
    await AccessControlService.require_kb_access(kb_id, tenant_id)

