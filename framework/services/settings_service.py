"""
Settings service for application, tenant, and user settings with hierarchical merge.
"""
import copy
import time
from typing import Any
from datetime import datetime
import uuid

from config.settings import settings as app_settings
from framework.database.connection import get_database
from framework.database.base import TenantData, UserData, TenantSettingsData, UserSettingsData
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# In-memory TTL cache for user settings (per-process, reduces DB load on every chat request).
_settings_cache: dict[str, tuple[dict[str, Any], float]] = {}
_SETTINGS_CACHE_TTL_SEC = 60  # 60s TTL for settings
_SETTINGS_CACHE_MAX_SIZE = 500  # Max cached user settings per process


def _evict_expired_settings():
    """Remove expired entries from settings cache."""
    now = time.time()
    expired = [k for k, (_, ts) in _settings_cache.items() if now - ts > _SETTINGS_CACHE_TTL_SEC]
    for k in expired:
        _settings_cache.pop(k, None)


def _maybe_evict_lru_settings():
    """If cache exceeds max size, evict oldest 20%."""
    if len(_settings_cache) > _SETTINGS_CACHE_MAX_SIZE:
        sorted_items = sorted(_settings_cache.items(), key=lambda x: x[1][1])
        to_remove = max(1, len(sorted_items) // 5)
        for k, _ in sorted_items[:to_remove]:
            _settings_cache.pop(k, None)


DEFAULT_SETTINGS = {
    "general": {
        "streamingEnabled": True,
        "verboseEnabled": True,
        # Default model is openai/gpt-5.2 which does NOT support "minimal".
        # Use the fastest supported option as a safe default.
        "reasoningEffort": "none",
        "titleRegenerationInterval": 10,
    },
    "personalization": {
        "baseStyleTone": "default",
        "customInstructions": "",
        "aboutUser": "",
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
        "selectedModel": "openai/gpt-5.2",
        "pinnedDefaultModel": None,
        "backgroundModel": "openai/gpt-5-nano",
    },
    "tools": {
        "selectedTools": []
    },
    "autocomplete": {
        "enabled": False,
        "triggerThreshold": 30,
        "debounceDelay": 1000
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
        """Get merged settings for a user. Hierarchy: DEFAULT <- tenant <- user."""
        # Check cache first
        cache_key = f"{tenant_id}:{user_id}"
        _evict_expired_settings()
        
        if cache_key in _settings_cache:
            cached_settings, cached_at = _settings_cache[cache_key]
            age_sec = time.time() - cached_at
            if age_sec < _SETTINGS_CACHE_TTL_SEC:
                logger.debug(f"Settings cache HIT for {user_id} (age={age_sec:.1f}s)")
                return copy.deepcopy(cached_settings)  # Return copy to avoid mutation
        
        if not self._db:
            await self.initialize()
        try:
            merged = copy.deepcopy(DEFAULT_SETTINGS)
            tenant_settings = await self._db.get_tenant_settings(tenant_id)
            if tenant_settings:
                merged = self._deep_merge(merged, tenant_settings.settings)
            user_settings = await self._db.get_user_settings(user_id)
            if user_settings:
                merged = self._deep_merge(merged, user_settings.settings)
            
            # Cache the result
            _maybe_evict_lru_settings()
            _settings_cache[cache_key] = (copy.deepcopy(merged), time.time())
            logger.debug(f"Settings cache MISS for {user_id} (cached new result)")
            
            return merged
        except Exception as e:
            logger.error(f"Error getting settings for user {user_id}: {e}")
            return copy.deepcopy(DEFAULT_SETTINGS)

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

            # Invalidate cache for this user
            cache_key = f"{tenant_id}:{user_id}"
            _settings_cache.pop(cache_key, None)

            # Return merged view
            return await self.get_settings(user_id, tenant_id)

        except Exception as e:
            # In dev mode, just return merged settings without persisting
            if app_settings.DEV_AUTH_BYPASS:
                logger.warning(f"Dev mode: returning merged settings without persisting (error: {e})")
                merged = self._deep_merge(copy.deepcopy(DEFAULT_SETTINGS), settings)
                return merged
            logger.error(f"Error updating user settings for {user_id}: {e}")
            raise

    async def update_tenant_settings(self, tenant_id: str, settings: dict[str, Any]) -> dict[str, Any]:
        """Update tenant-level default settings (partial update supported)."""
        if not self._db:
            await self.initialize()
        existing = await self._db.get_tenant_settings(tenant_id)
        updated_settings = self._deep_merge(existing.settings, settings) if existing else settings
        return (await self._db.upsert_tenant_settings(tenant_id, updated_settings)).settings

    async def reset_user_settings(self, user_id: str, tenant_id: str) -> dict[str, Any]:
        """Reset user settings to tenant defaults."""
        if not self._db:
            await self.initialize()
        await self._db.upsert_user_settings(user_id, tenant_id, {})
        
        # Invalidate cache for this user
        cache_key = f"{tenant_id}:{user_id}"
        _settings_cache.pop(cache_key, None)
        
        return await self.get_settings(user_id, tenant_id)

    def get_default_settings(self) -> dict[str, Any]:
        """Get default application settings."""
        return copy.deepcopy(DEFAULT_SETTINGS)

    async def get_or_create_tenant(self, name: str, auth0_tenant_id: str | None = None) -> TenantData:
        """Get or create a tenant."""
        if not self._db:
            await self.initialize()

        if auth0_tenant_id:
            tenant = await self._db.get_tenant_by_auth0_id(auth0_tenant_id)
            if tenant:
                return tenant

        tenant = await self._db.get_tenant_by_name(name)
        if tenant:
            return tenant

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

    def _deep_merge(self, base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
        """Deep merge dictionaries, with override taking precedence."""
        result = base.copy()
        for key, value in override.items():
            if key in result and isinstance(result[key], dict) and isinstance(value, dict):
                result[key] = self._deep_merge(result[key], value)
            else:
                result[key] = value
        return result


_settings_service: SettingsService | None = None


async def get_settings_service() -> SettingsService:
    """Get global settings service instance."""
    global _settings_service
    if _settings_service is None:
        _settings_service = SettingsService()
        await _settings_service.initialize()
    return _settings_service

