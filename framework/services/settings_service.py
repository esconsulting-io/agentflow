"""
Settings service for application and user settings.
"""

import copy
import time
from typing import Any

from config.settings import settings as app_settings
from framework.database.connection import get_current_tenant, get_database
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# In-memory TTL cache for user settings (per-process, reduces DB load on every chat request).
_settings_cache: dict[str, tuple[dict[str, Any], float]] = {}
_SETTINGS_CACHE_TTL_SEC = 300  # 5min TTL — settings rarely change mid-session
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
        "reasoningEffort": "minimal",
        "reasoningSummary": "auto",
        "followUpEnabled": True,
        "titleRegenerationInterval": 10,
    },
    "personalization": {
        "baseStyleTone": "default",
        "customInstructions": "",
        "aboutUser": "",
    },
    "appearance": {"chatBackgroundCss": ""},
    "capabilities": {"enableRetrieval": False, "enablePlanning": False, "enableReflection": False},
    "generation": {
        "maxTokensOverride": None,
        "topPOverride": None,
        "frequencyPenaltyOverride": None,
        "presencePenaltyOverride": None,
    },
    "model": {
        "selectedModel": "openai/gpt-5.4",
        "pinnedDefaultModel": None,
        "backgroundModel": "openai/gpt-5.4-mini",
        "subAgentModel": "openai/gpt-5.4-mini",
        "subAgentReasoningEffort": "none",
    },
    "tools": {"selectedTools": []},
    "autocomplete": {"enabled": False, "triggerThreshold": 30, "debounceDelay": 1000},
}


class SettingsService:
    """Service for managing user settings within a tenant's database."""

    def __init__(self):
        self._db = None

    async def initialize(self):
        """Initialize the service by connecting to database."""
        self._db = await get_database()

    async def get_settings(self, user_id: str) -> dict[str, Any]:
        """Get settings for a user. Hierarchy: DEFAULT <- user.

        Args:
            user_id: Auth0 user ID string

        Returns:
            Merged settings dictionary
        """
        # Cache key includes tenant to prevent cross-tenant hits in shared process
        tenant = get_current_tenant() or ""
        cache_key = f"{tenant}:{user_id}"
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
            user_settings = await self._db.get_user_settings(user_id)
            if user_settings:
                merged = self._deep_merge(merged, user_settings.settings)

            # Cache the result. `merged` is freshly built — store it directly and
            # return a copy to the caller so the cached reference stays unmodified.
            _maybe_evict_lru_settings()
            _settings_cache[cache_key] = (merged, time.time())
            logger.debug(f"Settings cache MISS for {user_id} (cached new result)")

            return copy.deepcopy(merged)
        except (ValueError, TypeError, RuntimeError) as e:
            logger.error(f"Error getting settings for user {user_id}: {e}")
            return copy.deepcopy(DEFAULT_SETTINGS)

    async def update_user_settings(self, user_id: str, settings: dict[str, Any]) -> dict[str, Any]:
        """
        Update user-level settings (partial update supported).

        Args:
            user_id: Auth0 user ID string
            settings: Partial or complete settings to update

        Returns:
            Updated merged settings
        """
        if not self._db:
            await self.initialize()

        try:
            # Get existing user settings
            existing = await self._db.get_user_settings(user_id)

            updated_settings = self._deep_merge(existing.settings, settings) if existing else settings

            # Upsert to database
            await self._db.upsert_user_settings(user_id, updated_settings)

            # Invalidate cache for this user
            tenant = get_current_tenant() or ""
            _settings_cache.pop(f"{tenant}:{user_id}", None)

            # Return merged view
            return await self.get_settings(user_id)

        except Exception as e:
            # In dev mode, just return merged settings without persisting
            if app_settings.DEV_AUTH_BYPASS:
                logger.warning(f"Dev mode: returning merged settings without persisting (error: {e})")
                merged = self._deep_merge(copy.deepcopy(DEFAULT_SETTINGS), settings)
                return merged
            logger.error(f"Error updating user settings for {user_id}: {e}")
            raise

    async def reset_user_settings(self, user_id: str) -> dict[str, Any]:
        """Reset user settings to defaults.

        Args:
            user_id: Auth0 user ID string

        Returns:
            Default settings
        """
        if not self._db:
            await self.initialize()
        await self._db.upsert_user_settings(user_id, {})

        # Invalidate cache for this user
        tenant = get_current_tenant() or ""
        _settings_cache.pop(f"{tenant}:{user_id}", None)

        return await self.get_settings(user_id)

    def get_default_settings(self) -> dict[str, Any]:
        """Get default application settings."""
        return copy.deepcopy(DEFAULT_SETTINGS)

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
