"""
Settings service for application and user settings.
"""

from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from config.settings import DEFAULT_AGENT_LLM_MODEL, DEFAULT_TOOL_LLM_MODEL, settings as app_settings
from framework.database.connection import get_current_tenant, get_database
from framework.llm.model_registry import (
    ReasoningEffortValue,
    get_supported_model_ids,
    normalize_supported_model_id,
)
from framework.logging.enhanced_logger import get_logger
from framework.personalization import (
    DEFAULT_PERSONALIZATION,
    validate_personalization_update,
)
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
_SETTINGS_CACHE_SCHEMA_VERSION = 1
_settings_cache = SharedCache(
    cache_name="user_settings",
    ttl_sec=_SETTINGS_CACHE_TTL_SEC,
    max_local_entries=_SETTINGS_CACHE_MAX_SIZE,
)


class _SettingsSectionPatch(BaseModel):
    """Base contract for a strict, partial settings section."""

    model_config = ConfigDict(extra="forbid", strict=True)


class GeneralSettingsPatch(_SettingsSectionPatch):
    streaming_enabled: bool = Field(default=True, alias="streamingEnabled")
    verbose_enabled: bool = Field(default=True, alias="verboseEnabled")
    reasoning_effort: ReasoningEffortValue = Field(default="low", alias="reasoningEffort")
    reasoning_summary: Literal["auto", "concise", "detailed"] = Field(default="auto", alias="reasoningSummary")
    follow_up_enabled: bool = Field(default=True, alias="followUpEnabled")
    title_regeneration_interval: int = Field(default=10, alias="titleRegenerationInterval", ge=1)


class PersonalizationSettingsPatch(_SettingsSectionPatch):
    about_user: str = Field(default=DEFAULT_PERSONALIZATION["aboutUser"], alias="aboutUser")

    @model_validator(mode="before")
    @classmethod
    def validate_personalization(cls, value: Any) -> Any:
        return validate_personalization_update(value)


class AppearanceSettingsPatch(_SettingsSectionPatch):
    chat_background_css: str = Field(default="", alias="chatBackgroundCss")


class CapabilitiesSettingsPatch(_SettingsSectionPatch):
    enable_reflection: bool = Field(default=False, alias="enableReflection")


class GenerationSettingsPatch(_SettingsSectionPatch):
    max_tokens_override: int | None = Field(default=None, alias="maxTokensOverride", ge=1)
    top_p_override: Annotated[float, Field(ge=0.0, le=1.0)] | None = Field(default=None, alias="topPOverride")
    frequency_penalty_override: Annotated[float, Field(ge=-2.0, le=2.0)] | None = Field(
        default=None,
        alias="frequencyPenaltyOverride",
    )
    presence_penalty_override: Annotated[float, Field(ge=-2.0, le=2.0)] | None = Field(
        default=None,
        alias="presencePenaltyOverride",
    )


_MODEL_ID_SCHEMA = {"enum": get_supported_model_ids()}


class ModelSettingsPatch(_SettingsSectionPatch):
    selected_model: str = Field(
        default=DEFAULT_AGENT_LLM_MODEL,
        alias="selectedModel",
        json_schema_extra=_MODEL_ID_SCHEMA,
    )
    pinned_default_model: str | None = Field(
        default=None,
        alias="pinnedDefaultModel",
        json_schema_extra=_MODEL_ID_SCHEMA,
    )
    background_model: str = Field(
        default=DEFAULT_TOOL_LLM_MODEL,
        alias="backgroundModel",
        json_schema_extra=_MODEL_ID_SCHEMA,
    )
    sub_agent_model: str | None = Field(
        default=DEFAULT_TOOL_LLM_MODEL,
        alias="subAgentModel",
        json_schema_extra=_MODEL_ID_SCHEMA,
    )
    sub_agent_reasoning_effort: ReasoningEffortValue | None = Field(
        default=None,
        alias="subAgentReasoningEffort",
    )

    @field_validator("selected_model", "background_model", mode="before")
    @classmethod
    def validate_required_model(cls, value: Any, info) -> str:
        field = cls.model_fields[info.field_name]
        normalized = normalize_supported_model_id(
            value,
            field_name=f"settings.model.{field.alias}",
            allow_none=False,
        )
        if normalized is None:  # pragma: no cover - allow_none=False guarantees a string
            raise ValueError(f"settings.model.{field.alias} is required")
        return normalized

    @field_validator("pinned_default_model", "sub_agent_model", mode="before")
    @classmethod
    def validate_nullable_model(cls, value: Any, info) -> str | None:
        field = cls.model_fields[info.field_name]
        return normalize_supported_model_id(value, field_name=f"settings.model.{field.alias}")


class AutocompleteSettingsPatch(_SettingsSectionPatch):
    enabled: bool = False
    trigger_threshold: int = Field(default=30, alias="triggerThreshold", ge=1)
    debounce_delay: int = Field(default=1000, alias="debounceDelay", ge=0)


SETTINGS_SECTION_MODELS: Final[dict[str, type[_SettingsSectionPatch]]] = {
    "general": GeneralSettingsPatch,
    "personalization": PersonalizationSettingsPatch,
    "appearance": AppearanceSettingsPatch,
    "capabilities": CapabilitiesSettingsPatch,
    "generation": GenerationSettingsPatch,
    "model": ModelSettingsPatch,
    "autocomplete": AutocompleteSettingsPatch,
}


class SettingsPatch(_SettingsSectionPatch):
    """Canonical strict contract for partial user-settings updates."""

    general: GeneralSettingsPatch = Field(default_factory=GeneralSettingsPatch)
    personalization: PersonalizationSettingsPatch = Field(default_factory=PersonalizationSettingsPatch)
    appearance: AppearanceSettingsPatch = Field(default_factory=AppearanceSettingsPatch)
    capabilities: CapabilitiesSettingsPatch = Field(default_factory=CapabilitiesSettingsPatch)
    generation: GenerationSettingsPatch = Field(default_factory=GenerationSettingsPatch)
    model: ModelSettingsPatch = Field(default_factory=ModelSettingsPatch)
    autocomplete: AutocompleteSettingsPatch = Field(default_factory=AutocompleteSettingsPatch)

    @model_validator(mode="before")
    @classmethod
    def reject_removed_sections(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        if "tools" in value:
            raise ValueError("settings.tools is no longer supported; use per-run selected_tools")
        for section_name in SETTINGS_SECTION_MODELS:
            if section_name in value and not isinstance(value[section_name], dict):
                raise ValueError(f"settings.{section_name} must be an object")
        return value

    def to_update_dict(self) -> dict[str, Any]:
        """Serialize only fields explicitly supplied by a PATCH caller."""
        return self.model_dump(mode="python", by_alias=True, exclude_unset=True)


DEFAULT_SETTINGS = SettingsPatch().model_dump(mode="python", by_alias=True)


class InvalidSettingsUpdateError(ValueError):
    """A direct service call supplied settings outside the public PATCH contract."""


class SettingsService:
    """Service for managing user settings within a tenant's database."""

    @staticmethod
    def _require_tenant_context(operation: str) -> str:
        tenant = get_current_tenant()
        if not tenant:
            raise RuntimeError(f"SettingsService.{operation} requires an active tenant context")
        return tenant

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
            current_settings = self._get_current_cached_settings(cached)
            if current_settings is not None:
                return self._deep_merge(current_settings, {})

            if "schemaVersion" not in cached:
                # Upgrade flat cache entries written before the versioned
                # envelope. This path is paid once per legacy entry.
                merged = self._deep_merge(DEFAULT_SETTINGS, self._normalize_settings(cached))
                await _settings_cache.set(cache_key, self._build_cache_value(merged))
                return merged

            # A different or malformed versioned envelope is not safe to
            # interpret. Treat it as a cache miss and reload the database.
            logger.debug(f"Settings cache version MISS for {user_id}")

        tenant = self._require_tenant_context("get_settings")
        try:
            db = await get_database()
            user_settings = await db.get_user_settings(user_id)
            override = self._normalize_settings(user_settings.settings if user_settings else {})
            merged = self._deep_merge(DEFAULT_SETTINGS, override)

            await _settings_cache.set(cache_key, self._build_cache_value(merged))
            logger.debug(f"Settings cache MISS for {user_id} (cached new result)")

            return merged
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
        incoming_settings = self._validate_settings_update(settings)
        try:
            db = await get_database()
            updated = await db.upsert_user_settings(user_id, incoming_settings)
            updated_settings = self._normalize_settings(updated.settings)
            merged = self._deep_merge(DEFAULT_SETTINGS, updated_settings)
            await _settings_cache.set(f"{tenant}:{user_id}", self._build_cache_value(merged))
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
        # only realistic failure is ``_validate_cache_context_value``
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
        await _settings_cache.set(f"{tenant}:{user_id}", self._build_cache_value(merged))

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
    def _validate_settings_update(settings: Any) -> dict[str, Any]:
        """Validate a direct service call against the public PATCH contract."""
        try:
            return SettingsPatch.model_validate(settings).to_update_dict()
        except ValidationError as exc:
            raise InvalidSettingsUpdateError(str(exc)) from exc

    @staticmethod
    def _build_cache_value(settings: dict[str, Any]) -> dict[str, Any]:
        """Wrap normalized merged settings in a versioned cache contract."""
        return {"schemaVersion": _SETTINGS_CACHE_SCHEMA_VERSION, "settings": settings}

    @staticmethod
    def _get_current_cached_settings(cached: dict[str, Any]) -> dict[str, Any] | None:
        """Return settings from the current cache contract, or None for legacy data."""
        if type(cached.get("schemaVersion")) is not int:  # bool is not a valid version
            return None
        if cached["schemaVersion"] != _SETTINGS_CACHE_SCHEMA_VERSION:
            return None
        settings = cached.get("settings")
        return settings if isinstance(settings, dict) else None

    @staticmethod
    def _normalize_settings(settings: Any) -> dict[str, Any]:
        """Return the valid canonical subset of legacy stored settings.

        Stored settings predate the strict PATCH contract. Reads therefore
        validate each known field independently, retaining valid siblings while
        dropping unknown sections, dead keys, malformed section shapes, and
        invalid values. The stored JSON is not rewritten.
        """
        if not isinstance(settings, dict):
            return {}

        normalized: dict[str, Any] = {}
        for section_name, section_model in SETTINGS_SECTION_MODELS.items():
            raw_section = settings.get(section_name)
            if not isinstance(raw_section, dict):
                continue

            normalized_section: dict[str, Any] = {}
            for field_name, field in section_model.model_fields.items():
                wire_name = field.alias or field_name
                if wire_name not in raw_section:
                    continue
                try:
                    field_patch = section_model.model_validate({wire_name: raw_section[wire_name]})
                except (ValueError, TypeError):
                    continue
                normalized_section.update(field_patch.model_dump(mode="python", by_alias=True, exclude_unset=True))

            if normalized_section:
                normalized[section_name] = normalized_section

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
