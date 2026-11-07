"""
Settings service for application and user settings.
"""

from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import settings as app_settings
from framework.database.connection import get_current_tenant, get_database
from framework.extensions.registry import extension_registry
from framework.logging.enhanced_logger import get_logger
from framework.personalization import (
    DEFAULT_PERSONALIZATION,
    validate_personalization_update,
)
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache, invalidate_user_prompt_block_cache
from framework.services.chat_background_css import validate_chat_background_css
from framework.services.tenant_config_service import get_tenant_chat_settings, update_tenant_chat_settings

logger = get_logger()

# Sentinel used by _deep_merge to distinguish "missing key" from "explicit None".
_SENTINEL: Final[object] = object()


class _SettingsSectionPatch(BaseModel):
    """Base contract for a strict, partial settings section."""

    model_config = ConfigDict(extra="forbid", strict=True)


class GeneralSettingsPatch(_SettingsSectionPatch):
    streaming_enabled: bool = Field(default=True, alias="streamingEnabled")
    verbose_enabled: bool = Field(default=True, alias="verboseEnabled")
    follow_up_enabled: bool = Field(default=True, alias="followUpEnabled")
    title_regeneration_interval: int = Field(default=10, alias="titleRegenerationInterval", ge=1)
    show_reasoning: bool = Field(default=True, alias="showReasoning")


class PersonalizationSettingsPatch(_SettingsSectionPatch):
    about_user: str = Field(default=DEFAULT_PERSONALIZATION["aboutUser"], alias="aboutUser")
    nickname: str = Field(default=DEFAULT_PERSONALIZATION["nickname"], alias="nickname")
    role: str = Field(default=DEFAULT_PERSONALIZATION["role"], alias="role")
    location: str = Field(default=DEFAULT_PERSONALIZATION["location"], alias="location")

    @model_validator(mode="before")
    @classmethod
    def validate_personalization(cls, value: Any) -> Any:
        return validate_personalization_update(value)


class AppearanceSettingsPatch(_SettingsSectionPatch):
    chat_background_css: str = Field(default="", alias="chatBackgroundCss")

    @field_validator("chat_background_css")
    @classmethod
    def validate_chat_background(cls, value: str) -> str:
        return validate_chat_background_css(value)


class CapabilitiesSettingsPatch(_SettingsSectionPatch):
    memory_enabled: bool = Field(default=True, alias="memoryEnabled")


class ModelSettingsPatch(_SettingsSectionPatch):
    selected_chat_agent_id: str | None = Field(
        default=None,
        alias="selectedChatAgentId",
        min_length=1,
        max_length=255,
        pattern=r"^\S(?:.*\S)?$",
    )


class AutocompleteSettingsPatch(_SettingsSectionPatch):
    enabled: bool = False
    trigger_threshold: int = Field(default=30, alias="triggerThreshold", ge=1)
    debounce_delay: int = Field(default=1000, alias="debounceDelay", ge=0)


SETTINGS_SECTION_MODELS: Final[dict[str, type[_SettingsSectionPatch]]] = {
    "general": GeneralSettingsPatch,
    "personalization": PersonalizationSettingsPatch,
    "appearance": AppearanceSettingsPatch,
    "capabilities": CapabilitiesSettingsPatch,
    "model": ModelSettingsPatch,
    "autocomplete": AutocompleteSettingsPatch,
}


class SettingsPatch(_SettingsSectionPatch):
    """Canonical strict contract for partial user-settings updates."""

    general: GeneralSettingsPatch = Field(default_factory=GeneralSettingsPatch)
    personalization: PersonalizationSettingsPatch = Field(default_factory=PersonalizationSettingsPatch)
    appearance: AppearanceSettingsPatch = Field(default_factory=AppearanceSettingsPatch)
    capabilities: CapabilitiesSettingsPatch = Field(default_factory=CapabilitiesSettingsPatch)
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


class GeneralSettings(_SettingsSectionPatch):
    streaming_enabled: bool = Field(alias="streamingEnabled")
    verbose_enabled: bool = Field(alias="verboseEnabled")
    follow_up_enabled: bool = Field(alias="followUpEnabled")
    title_regeneration_interval: int = Field(alias="titleRegenerationInterval", ge=1)
    show_reasoning: bool = Field(alias="showReasoning")


class PersonalizationSettings(_SettingsSectionPatch):
    about_user: str = Field(alias="aboutUser")
    nickname: str = Field(alias="nickname")
    role: str = Field(alias="role")
    location: str = Field(alias="location")

    @model_validator(mode="before")
    @classmethod
    def validate_personalization(cls, value: Any) -> Any:
        return validate_personalization_update(value)


class AppearanceSettings(_SettingsSectionPatch):
    chat_background_css: str = Field(alias="chatBackgroundCss")


class CapabilitiesSettings(_SettingsSectionPatch):
    memory_enabled: bool = Field(alias="memoryEnabled")


class ModelSettings(_SettingsSectionPatch):
    selected_chat_agent_id: str | None = Field(
        alias="selectedChatAgentId",
        min_length=1,
        max_length=255,
        pattern=r"^\S(?:.*\S)?$",
    )


class AutocompleteSettings(_SettingsSectionPatch):
    enabled: bool
    trigger_threshold: int = Field(alias="triggerThreshold", ge=1)
    debounce_delay: int = Field(alias="debounceDelay", ge=0)


class SettingsDocument(_SettingsSectionPatch):
    """Canonical complete settings document returned by every read or mutation."""

    general: GeneralSettings
    personalization: PersonalizationSettings
    appearance: AppearanceSettings
    capabilities: CapabilitiesSettings
    model: ModelSettings
    autocomplete: AutocompleteSettings


DEFAULT_SETTINGS = SettingsPatch().model_dump(mode="python", by_alias=True)


class SettingsService:
    """Manage chat settings at the ownership scope selected by installed extensions."""

    @staticmethod
    def _require_tenant_context(operation: str) -> str:
        tenant = get_current_tenant()
        if not tenant:
            raise RuntimeError(f"SettingsService.{operation} requires an active tenant context")
        return tenant

    async def get_settings(self, user_id: str, *, session: AsyncSession | None = None) -> dict[str, Any]:
        """Get application defaults plus the installation-selected user or tenant overrides.

        Args:
            user_id: Canonical principal ID string
            session: An existing tenant transaction to reuse, when provided.

        Returns:
            Merged settings dictionary (treat as immutable)
        """
        self._require_tenant_context("get_settings")

        if extension_registry.uses_tenant_chat_settings():
            tenant_settings = (
                await get_tenant_chat_settings() if session is None else await get_tenant_chat_settings(session=session)
            )
            return self._complete_settings(self._validate_stored_settings(tenant_settings))

        try:
            db = await get_database()
            user_settings = (
                await db.get_user_settings(user_id)
                if session is None
                else await db.get_user_settings(user_id, session=session)
            )
        except (ValueError, TypeError, RuntimeError) as e:
            if app_settings.DEV_AUTH_BYPASS:
                logger.warning(f"Dev mode: returning default settings without persistence (error: {e})")
                return self._complete_settings({})
            raise

        override = self._validate_stored_settings(user_settings.settings if user_settings else {})
        return self._complete_settings(override)

    async def update_settings(
        self, user_id: str, settings: SettingsPatch, *, is_tenant_admin: bool = False
    ) -> dict[str, Any]:
        """
        Update settings at the configured scope; shared writes require tenant-admin authority.

        Args:
            user_id: Canonical principal ID string
            settings: Partial or complete settings to update

        Returns:
            Updated merged settings
        """
        tenant = self._require_tenant_context("update_settings")
        incoming_settings = settings.to_update_dict()
        if extension_registry.uses_tenant_chat_settings():
            if not is_tenant_admin:
                raise PermissionError("Tenant admin permission required for shared chat settings.")
            updated_settings = await update_tenant_chat_settings(incoming_settings, updated_by=user_id)
            invalidate_tenant_prompt_block_cache(tenant)
            return self._complete_settings(updated_settings)
        try:
            db = await get_database()
            updated = await db.upsert_user_settings(
                user_id,
                incoming_settings,
                validate_merged=self._validate_stored_settings,
            )
        except ValidationError:
            raise
        except Exception as e:
            # In dev mode, just return merged settings without persisting
            if app_settings.DEV_AUTH_BYPASS:
                logger.warning(f"Dev mode: returning merged settings without persisting (error: {e})")
                merged = self._complete_settings(incoming_settings)
            else:
                logger.error(f"Error updating user settings for {user_id}: {e}")
                raise
        else:
            merged = self._complete_settings(updated.settings)

        # Prompt-block invalidation is best-effort after the durable settings
        # write; a bad cache-context value must not turn a successful update
        # into an apparent database failure.
        try:
            invalidate_user_prompt_block_cache(tenant_id=tenant, user_id=user_id)
        except ValueError as e:
            logger.warning(f"Failed to invalidate prompt-block cache for {user_id}: {e}")

        return merged

    async def reset_settings(self, user_id: str, *, is_tenant_admin: bool = False) -> dict[str, Any]:
        """Reset settings at the configured scope to application defaults.

        Args:
            user_id: Canonical principal ID string

        Returns:
            Default settings
        """
        tenant = self._require_tenant_context("reset_settings")
        if extension_registry.uses_tenant_chat_settings():
            if not is_tenant_admin:
                raise PermissionError("Tenant admin permission required for shared chat settings.")
            await update_tenant_chat_settings({}, updated_by=user_id, replace=True)
            invalidate_tenant_prompt_block_cache(tenant)
            return self._complete_settings({})
        db = await get_database()
        await db.replace_user_settings(user_id, {})

        merged = self._complete_settings({})

        # Best-effort prompt-block invalidation; see update_settings.
        try:
            invalidate_user_prompt_block_cache(tenant_id=tenant, user_id=user_id)
        except ValueError as e:
            logger.warning(f"Failed to invalidate prompt-block cache for {user_id}: {e}")

        return merged

    def get_default_settings(self) -> dict[str, Any]:
        """Get default application settings (freshly owned copy)."""
        return self._complete_settings({})

    @staticmethod
    def _validate_stored_settings(settings: Any) -> dict[str, Any]:
        """Validate persisted settings against the same public wire contract."""
        return SettingsPatch.model_validate(settings).to_update_dict()

    @staticmethod
    def _complete_settings(override: dict[str, Any]) -> dict[str, Any]:
        merged = SettingsService._deep_merge(DEFAULT_SETTINGS, override)
        return SettingsDocument.model_validate(merged).model_dump(mode="python", by_alias=True)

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
