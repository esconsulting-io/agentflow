"""
Settings service for application and user settings.
"""

from typing import Any, Final

from config.settings import DEFAULT_AGENT_LLM_MODEL, DEFAULT_TOOL_LLM_MODEL, settings as app_settings
from framework.database.connection import get_current_tenant, get_database
from framework.llm.model_registry import normalize_supported_model_id
from framework.logging.enhanced_logger import get_logger
from framework.personalization import DEFAULT_PERSONALIZATION, normalize_personalization_update
from framework.prompts.block_registry import invalidate_user_prompt_block_cache
from framework.utils.shared_cache import SharedCache

logger = get_logger()

# Sentinel used by _deep_merge to distinguish "missing key" from "explicit None".
_SENTINEL: Final[object] = object()

# Shared-cache for merged user settings. Backed by Redis when ``REDIS_URL``
# is configured so every worker doesn't independently pay the DB fetch +
# deep-merge cost once per TTL window. Falls back to in-process TTL+LRU
# when Redis is unavailable.
#
# Cache key: ``{tenant}:{user_id}`` — same scheme the per-process cache
# used, so the cross-worker sharing is transparent to callers.
_SETTINGS_CACHE_TTL_SEC = 300  # 5min TTL — settings rarely change mid-session
_SETTINGS_CACHE_MAX_SIZE = 500  # Max cached user settings per process (local fallback)
MODEL_SETTING_FIELDS: Final[frozenset[str]] = frozenset(
    {"selectedModel", "pinnedDefaultModel", "backgroundModel", "subAgentModel"}
)
NULLABLE_MODEL_SETTING_FIELDS: Final[frozenset[str]] = frozenset({"pinnedDefaultModel", "subAgentModel"})

_settings_cache = SharedCache(
    cache_name="user_settings",
    ttl_sec=_SETTINGS_CACHE_TTL_SEC,
    max_local_entries=_SETTINGS_CACHE_MAX_SIZE,
)


class ToolSettingsContractError(ValueError):
    """Raised when persisted or submitted tool settings violate the exact contract."""


DEFAULT_SETTINGS = {
    "general": {
        "streamingEnabled": True,
        "verboseEnabled": True,
        "reasoningEffort": "low",
        "reasoningSummary": "auto",
        "followUpEnabled": True,
        "titleRegenerationInterval": 10,
    },
    "personalization": dict(DEFAULT_PERSONALIZATION),
    "appearance": {"chatBackgroundCss": ""},
    "capabilities": {"enablePlanning": False, "enableReflection": False},
    "generation": {
        "maxTokensOverride": None,
        "topPOverride": None,
        "frequencyPenaltyOverride": None,
        "presencePenaltyOverride": None,
    },
    "model": {
        "selectedModel": DEFAULT_AGENT_LLM_MODEL,
        "pinnedDefaultModel": None,
        "backgroundModel": DEFAULT_TOOL_LLM_MODEL,
        "subAgentModel": DEFAULT_TOOL_LLM_MODEL,
        "subAgentReasoningEffort": "none",
    },
    "tools": {"selectedTools": [], "hasExplicitToolSelection": False},
    "autocomplete": {"enabled": False, "triggerThreshold": 30, "debounceDelay": 1000},
}


def normalize_model_settings(model_settings: dict[str, Any], *, strict: bool = False) -> dict[str, Any]:
    """Normalize known model setting values, preserving unrelated settings."""
    normalized = dict(model_settings)
    for key in MODEL_SETTING_FIELDS:
        if key not in normalized:
            continue
        value = normalized[key]
        if value is None:
            if key in NULLABLE_MODEL_SETTING_FIELDS:
                continue
            if strict:
                normalize_supported_model_id(value, field_name=f"settings.model.{key}", allow_none=False)
            normalized.pop(key, None)
            continue
        try:
            normalized[key] = normalize_supported_model_id(value, field_name=f"settings.model.{key}")
        except ValueError:
            if strict:
                raise
            normalized.pop(key, None)
    return normalized


def validate_tool_settings(tool_settings: dict[str, Any]) -> dict[str, Any]:
    """Validate the persisted chat tool-selection settings shape."""
    validated = dict(tool_settings)
    required_fields = ("selectedTools", "hasExplicitToolSelection")

    missing = [field for field in required_fields if field not in validated]
    if missing:
        raise ToolSettingsContractError(f"settings.tools.{missing[0]} is required")

    selected_tools = validated.get("selectedTools")
    if not isinstance(selected_tools, list):
        raise ToolSettingsContractError("settings.tools.selectedTools must be a list")
    for index, tool_name in enumerate(selected_tools):
        if not isinstance(tool_name, str):
            raise ToolSettingsContractError(f"settings.tools.selectedTools[{index}] must be a string")
        if not tool_name:
            raise ToolSettingsContractError(f"settings.tools.selectedTools[{index}] cannot be empty")
        if tool_name != tool_name.strip():
            raise ToolSettingsContractError(
                f"settings.tools.selectedTools[{index}] cannot include leading or trailing whitespace"
            )

    has_explicit_selection = validated.get("hasExplicitToolSelection")
    if not isinstance(has_explicit_selection, bool):
        raise ToolSettingsContractError("settings.tools.hasExplicitToolSelection must be a boolean")

    if has_explicit_selection is False and selected_tools:
        raise ToolSettingsContractError(
            "settings.tools.selectedTools must be empty when hasExplicitToolSelection is false"
        )

    return validated


class SettingsService:
    """Service for managing user settings within a tenant's database."""

    @staticmethod
    def _require_tenant_context(operation: str) -> str:
        tenant = get_current_tenant()
        if not tenant:
            raise RuntimeError(f"SettingsService.{operation} requires an active tenant context")
        return tenant

    async def initialize(self):
        """Initialize the service.

        Kept for backwards compatibility with callers that await service
        startup. Tenant databases are resolved per call so the singleton never
        pins the first tenant that touched it.
        """
        return None

    async def get_settings(self, user_id: str) -> dict[str, Any]:
        """Get settings for a user. Hierarchy: DEFAULT <- user.

        Results are cached in a ``SharedCache`` keyed by
        ``{tenant}:{user_id}``. Redis-backed when ``REDIS_URL`` is set so
        multi-worker deployments share hits across replicas; falls back to
        in-process TTL+LRU otherwise. Every call returns a freshly owned
        dict (Redis deserialization guarantees no shared references; local
        fallback returns the same stored reference), so callers must still
        treat the result as immutable.

        Args:
            user_id: Auth0 user ID string

        Returns:
            Merged settings dictionary (treat as immutable)
        """
        # Cache key includes tenant to prevent cross-tenant hits in shared process
        tenant = self._require_tenant_context("get_settings")
        cache_key = f"{tenant}:{user_id}"

        cached = await _settings_cache.get(cache_key)
        if isinstance(cached, dict):
            logger.debug(f"Settings cache HIT for {user_id}")
            return cached

        tenant = self._require_tenant_context("get_settings")
        try:
            db = await get_database()
            user_settings = await db.get_user_settings(user_id)
            stored_settings = self._validate_tool_settings_if_present(user_settings.settings if user_settings else {})
            override = self._normalize_settings(stored_settings)
            merged = self._deep_merge(DEFAULT_SETTINGS, override)

            await _settings_cache.set(cache_key, merged)
            logger.debug(f"Settings cache MISS for {user_id} (cached new result)")

            return merged
        except ToolSettingsContractError:
            raise
        except (ValueError, TypeError, RuntimeError) as e:
            logger.error(f"Error getting settings for user {user_id}: {e}")
            # Return a freshly owned copy rather than DEFAULT_SETTINGS directly
            # so accidental mutation by the caller doesn't poison the constant.
            return self._deep_merge(DEFAULT_SETTINGS, {})

    async def update_user_settings(self, user_id: str, settings: dict[str, Any]) -> dict[str, Any]:
        """
        Update user-level settings (partial update supported).

        Args:
            user_id: Auth0 user ID string
            settings: Partial or complete settings to update

        Returns:
            Updated merged settings
        """
        tenant = self._require_tenant_context("update_user_settings")
        validated_settings = self._validate_tool_settings_if_present(settings)
        incoming_settings = self._normalize_settings(validated_settings, strict_model_settings=True)
        try:
            db = await get_database()
            # Get existing user settings
            existing = await db.get_user_settings(user_id)

            existing_settings = (
                self._normalize_settings(self._validate_tool_settings_if_present(existing.settings)) if existing else {}
            )
            updated_settings = self._deep_merge(existing_settings, incoming_settings)

            # Upsert to database
            await db.upsert_user_settings(user_id, updated_settings)

            # Write the fresh merged view through the cache so every worker
            # sees the update on its next read. We recompute locally rather
            # than round-tripping the DB + cache.get() chain.
            merged = self._deep_merge(DEFAULT_SETTINGS, updated_settings)
            await _settings_cache.set(f"{tenant}:{user_id}", merged)
        except ToolSettingsContractError:
            raise
        except Exception as e:
            # In dev mode, just return merged settings without persisting
            if app_settings.DEV_AUTH_BYPASS:
                logger.warning(f"Dev mode: returning merged settings without persisting (error: {e})")
                merged = self._deep_merge(DEFAULT_SETTINGS, incoming_settings)
            else:
                logger.error(f"Error updating user settings for {user_id}: {e}")
                raise

        # Cache invalidation runs after the DB + settings-cache write so a
        # failure here can't masquerade as a database error. Best-effort:
        # the next read will repopulate from the source of truth. The
        # only realistic failure is ``_normalize_cache_context_value``
        # raising ``ValueError`` on a bad tenant/user id.
        try:
            invalidate_user_prompt_block_cache(tenant_id=tenant, user_id=user_id)
        except ValueError as e:
            logger.warning(f"Failed to invalidate prompt-block cache for {user_id}: {e}")

        return merged

    async def reset_user_settings(self, user_id: str) -> dict[str, Any]:
        """Reset user settings to defaults.

        Args:
            user_id: Auth0 user ID string

        Returns:
            Default settings
        """
        tenant = self._require_tenant_context("reset_user_settings")
        db = await get_database()
        await db.upsert_user_settings(user_id, {})

        # Write defaults through the cache so every worker sees the reset.
        merged = self._deep_merge(DEFAULT_SETTINGS, {})
        await _settings_cache.set(f"{tenant}:{user_id}", merged)

        # Best-effort cache invalidation — see update_user_settings for
        # the rationale. ValueError surfaces on bad tenant/user id, which
        # we don't want to convert into a 500 after the reset has
        # already persisted.
        try:
            invalidate_user_prompt_block_cache(tenant_id=tenant, user_id=user_id)
        except ValueError as e:
            logger.warning(f"Failed to invalidate prompt-block cache for {user_id}: {e}")

        return merged

    def get_default_settings(self) -> dict[str, Any]:
        """Get default application settings (freshly owned copy)."""
        return self._deep_merge(DEFAULT_SETTINGS, {})

    @staticmethod
    def _validate_tool_settings_if_present(settings: dict[str, Any]) -> dict[str, Any]:
        validated = SettingsService._deep_merge(settings, {})
        tool_settings = validated.get("tools")
        if tool_settings is None:
            return validated
        if not isinstance(tool_settings, dict):
            raise ToolSettingsContractError("settings.tools must be an object")
        validated["tools"] = validate_tool_settings(tool_settings)
        return validated

    @staticmethod
    def _normalize_settings(settings: dict[str, Any], *, strict_model_settings: bool = False) -> dict[str, Any]:
        normalized = SettingsService._deep_merge(settings, {})
        model_settings = normalized.get("model")
        if model_settings is not None:
            if not isinstance(model_settings, dict):
                if strict_model_settings:
                    raise ValueError("settings.model must be an object")
                normalized.pop("model", None)
            else:
                normalized["model"] = normalize_model_settings(model_settings, strict=strict_model_settings)
        personalization = normalized.get("personalization")
        if isinstance(personalization, dict):
            normalized["personalization"] = normalize_personalization_update(personalization)
        return normalized

    @staticmethod
    def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
        """Deep merge two dicts, returning a structure with no shared dict/list
        references with ``base``.

        Nested dicts are always freshly constructed. Nested lists are shallow
        copied. Primitive/immutable values (str, int, float, bool, None) are
        passed through by reference since they cannot be mutated.

        Override values always win; override-only keys are added last.
        """
        result: dict[str, Any] = {}
        for key, base_value in base.items():
            override_value = override.get(key, _SENTINEL)
            if isinstance(base_value, dict):
                nested_override = override_value if isinstance(override_value, dict) else {}
                result[key] = SettingsService._deep_merge(base_value, nested_override)
            elif override_value is _SENTINEL:
                # No override: clone lists so caller mutation doesn't touch base.
                result[key] = list(base_value) if isinstance(base_value, list) else base_value
            else:
                result[key] = list(override_value) if isinstance(override_value, list) else override_value

        for key, override_value in override.items():
            if key in result:
                continue
            if isinstance(override_value, dict):
                result[key] = SettingsService._deep_merge(override_value, {})
            elif isinstance(override_value, list):
                result[key] = list(override_value)
            else:
                result[key] = override_value
        return result


_settings_service: SettingsService | None = None


async def get_settings_service() -> SettingsService:
    """Get global settings service instance."""
    global _settings_service
    if _settings_service is None:
        _settings_service = SettingsService()
    return _settings_service
