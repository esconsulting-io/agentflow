"""
Settings service for managing application, tenant, and user settings.

This service provides a high-level interface for settings management with:
- Default application settings
- Tenant-level defaults
- Per-user overrides
- Deep merge logic for hierarchical settings
"""

from typing import Any
from datetime import datetime
import uuid

from framework.database.connection import get_database
from framework.database.base import TenantData, UserData, TenantSettingsData, UserSettingsData
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


# Default application settings (fallback when no tenant/user settings exist)
DEFAULT_SETTINGS = {
    "general": {
        "streamingEnabled": True,
        "verboseEnabled": True,
        "reasoningEffort": "minimal",
        "titleRegenerationInterval": 10
    },
    "appearance": {
        "chatBackgroundCss": ""
    },
    "capabilities": {
        "enableRetrieval": False,
        "enablePlanning": False,
        "enableReflection": False
    },
    "generation": {
        "maxTokensOverride": None,
        "topPOverride": None,
        "frequencyPenaltyOverride": None,
        "presencePenaltyOverride": None
    },
    "model": {
        "selectedModel": "openai/gpt-5-mini",
        "pinnedDefaultModel": None
    },
    "tools": {
        "selectedTools": []
    }
}


class SettingsService:
    """Service for managing settings with tenant and user hierarchies."""

    def __init__(self):
        self._db = None

    async def initialize(self):
        """Initialize the service by connecting to database."""
        self._db = await get_database()

    async def get_settings(self, user_id: str, tenant_id: str) -> dict[str, Any]:
        """
        Get merged settings for a user.
        
        Hierarchy: DEFAULT_SETTINGS <- tenant_settings <- user_settings
        
        Args:
            user_id: User UUID
            tenant_id: Tenant UUID
            
        Returns:
            Merged settings dictionary
        """
        if not self._db:
            await self.initialize()

        try:
            # Start with default settings
            merged = DEFAULT_SETTINGS.copy()

            # Overlay tenant settings
            tenant_settings = await self._db.get_tenant_settings(tenant_id)
            if tenant_settings:
                merged = self._deep_merge(merged, tenant_settings.settings)

            # Overlay user settings
            user_settings = await self._db.get_user_settings(user_id)
            if user_settings:
                merged = self._deep_merge(merged, user_settings.settings)

            return merged

        except Exception as e:
            logger.error(f"Error getting settings for user {user_id}: {e}")
            # Fallback to defaults
            return DEFAULT_SETTINGS.copy()

    async def update_user_settings(
        self, user_id: str, tenant_id: str, settings: dict[str, Any]
    ) -> dict[str, Any]:
        """
        Update user-level settings (partial update supported).
        
        Args:
            user_id: User UUID
            tenant_id: Tenant UUID
            settings: Partial or complete settings to update
            
        Returns:
            Updated merged settings
        """
        if not self._db:
            await self.initialize()

        try:
            # Get existing user settings
            existing = await self._db.get_user_settings(user_id)
            
            if existing:
                # Merge new settings with existing
                updated_settings = self._deep_merge(existing.settings, settings)
            else:
                # First time setting user settings
                updated_settings = settings

            # Upsert to database
            await self._db.upsert_user_settings(user_id, tenant_id, updated_settings)

            # Return merged view
            return await self.get_settings(user_id, tenant_id)

        except Exception as e:
            logger.error(f"Error updating user settings for {user_id}: {e}")
            raise

    async def update_tenant_settings(
        self, tenant_id: str, settings: dict[str, Any]
    ) -> dict[str, Any]:
        """
        Update tenant-level default settings (partial update supported).
        
        Args:
            tenant_id: Tenant UUID
            settings: Partial or complete settings to update
            
        Returns:
            Updated tenant settings
        """
        if not self._db:
            await self.initialize()

        try:
            # Get existing tenant settings
            existing = await self._db.get_tenant_settings(tenant_id)
            
            if existing:
                # Merge new settings with existing
                updated_settings = self._deep_merge(existing.settings, settings)
            else:
                # First time setting tenant settings
                updated_settings = settings

            # Upsert to database
            result = await self._db.upsert_tenant_settings(tenant_id, updated_settings)
            return result.settings

        except Exception as e:
            logger.error(f"Error updating tenant settings for {tenant_id}: {e}")
            raise

    async def reset_user_settings(self, user_id: str, tenant_id: str) -> dict[str, Any]:
        """
        Reset user settings to tenant defaults.
        
        Args:
            user_id: User UUID
            tenant_id: Tenant UUID
            
        Returns:
            Merged settings (tenant defaults)
        """
        if not self._db:
            await self.initialize()

        try:
            # Delete user settings by upserting empty dict
            await self._db.upsert_user_settings(user_id, tenant_id, {})
            
            # Return tenant defaults
            return await self.get_settings(user_id, tenant_id)

        except Exception as e:
            logger.error(f"Error resetting user settings for {user_id}: {e}")
            raise

    async def get_or_create_tenant(
        self, name: str, auth0_tenant_id: str | None = None
    ) -> TenantData:
        """
        Get or create a tenant.
        
        Args:
            name: Tenant name
            auth0_tenant_id: Optional Auth0 tenant identifier
            
        Returns:
            TenantData
        """
        if not self._db:
            await self.initialize()

        # Try to get existing tenant
        if auth0_tenant_id:
            tenant = await self._db.get_tenant_by_auth0_id(auth0_tenant_id)
            if tenant:
                return tenant

        tenant = await self._db.get_tenant_by_name(name)
        if tenant:
            return tenant

        # Create new tenant
        tenant_data = TenantData(
            id=str(uuid.uuid4()),
            name=name,
            auth0_tenant_id=auth0_tenant_id,
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
            is_active=True,
            metadata={}
        )
        
        created = await self._db.create_tenant(tenant_data)
        
        # Initialize with default settings
        await self._db.upsert_tenant_settings(created.id, DEFAULT_SETTINGS.copy())
        
        logger.info(f"Created new tenant: {name} (ID: {created.id})")
        return created

    async def get_or_create_user(
        self, tenant_id: str, auth0_user_id: str, email: str
    ) -> UserData:
        """
        Get or create a user.
        
        Args:
            tenant_id: Tenant UUID
            auth0_user_id: Auth0 user identifier
            email: User email
            
        Returns:
            UserData
        """
        if not self._db:
            await self.initialize()

        # Try to get existing user
        user = await self._db.get_user_by_auth0_id(auth0_user_id)
        if user:
            return user

        # Create new user
        user_data = UserData(
            id=str(uuid.uuid4()),
            tenant_id=tenant_id,
            auth0_user_id=auth0_user_id,
            email=email,
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
            is_active=True,
            metadata={}
        )
        
        created = await self._db.create_user(user_data)
        logger.info(f"Created new user: {email} (ID: {created.id})")
        return created

    def get_default_settings(self) -> dict[str, Any]:
        """
        Get application default settings.
        
        Returns:
            Default settings dictionary
        """
        return DEFAULT_SETTINGS.copy()

    def _deep_merge(self, base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
        """
        Deep merge two dictionaries, with override taking precedence.
        
        Args:
            base: Base dictionary
            override: Override dictionary
            
        Returns:
            Merged dictionary
        """
        result = base.copy()
        
        for key, value in override.items():
            if key in result and isinstance(result[key], dict) and isinstance(value, dict):
                # Recursively merge nested dictionaries
                result[key] = self._deep_merge(result[key], value)
            else:
                # Override value (including None, which allows resetting to None)
                result[key] = value
        
        return result


# Global service instance
_settings_service: SettingsService | None = None


async def get_settings_service() -> SettingsService:
    """Get the global settings service instance."""
    global _settings_service
    
    if _settings_service is None:
        _settings_service = SettingsService()
        await _settings_service.initialize()
    
    return _settings_service

