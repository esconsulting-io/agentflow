"""
Read effective chat settings for the current tenant and user.
"""

from typing import Any

from pydantic import Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.config.settings import settings as app_settings
from agentflow_core.content_sources.registry import extension_registry
from agentflow_core.database.connection import get_database, require_current_tenant
from agentflow_core.database.user_settings_store import UserSettingsStore
from agentflow_core.models.settings_patch import _SettingsSectionPatch
from agentflow_core.models.stored_settings import StoredSettings
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.personalization import (
    DETECTED_TIMEZONE_FIELD,
    validate_stored_personalization,
)
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.settings.tenant_config_store import get_tenant_chat_settings
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.settings_merge import merge_settings_objects

logger = get_logger()


async def get_user_settings_store() -> UserSettingsStore:
    return UserSettingsStore(await get_database())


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
    detected_timezone: str = Field(alias=DETECTED_TIMEZONE_FIELD)

    @model_validator(mode="before")
    @classmethod
    def validate_personalization(cls, value: Any) -> Any:
        return validate_stored_personalization(value)


class AppearanceSettings(_SettingsSectionPatch):
    chat_background_css: str = Field(alias="chatBackgroundCss")


class CapabilitiesSettings(_SettingsSectionPatch):
    memory_enabled: bool = Field(alias="memoryEnabled")
    memory_learning_enabled: bool = Field(alias="memoryLearningEnabled")
    chat_search_enabled: bool = Field(alias="chatSearchEnabled")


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


DEFAULT_SETTINGS = StoredSettings().model_dump(mode="python", by_alias=True)


class SettingsReader:
    """Read chat settings at the ownership scope selected by installed extensions."""

    @staticmethod
    def _require_tenant_context(operation: str) -> str:
        return require_current_tenant(f"SettingsService.{operation} requires an active tenant context")

    async def get_settings(self, user_id: str, *, session: AsyncSession | None = None) -> JsonObject:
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
            merged = self._complete_settings(self._validate_stored_settings(tenant_settings))
            store = await get_user_settings_store()
            user_settings = (
                await store.get_user_settings(user_id)
                if session is None
                else await store.get_user_settings(user_id, session=session)
            )
            user_override = self._validate_stored_settings(user_settings.settings if user_settings else {})
            detected = self._complete_settings(user_override)["personalization"][DETECTED_TIMEZONE_FIELD]
            merged["personalization"][DETECTED_TIMEZONE_FIELD] = detected
            return merged

        try:
            store = await get_user_settings_store()
            user_settings = (
                await store.get_user_settings(user_id)
                if session is None
                else await store.get_user_settings(user_id, session=session)
            )
        except (ValueError, TypeError, RuntimeError) as e:
            if app_settings.DEV_AUTH_BYPASS:
                logger.warning(
                    "Dev mode: returning default settings without persistence",
                    event="settings.get.dev_default_fallback",
                    data={"user_id": user_id, **exception_log_data(e)},
                )
                return self._complete_settings({})
            raise

        override = self._validate_stored_settings(user_settings.settings if user_settings else {})
        return self._complete_settings(override)

    def get_default_settings(self) -> JsonObject:
        """Get default application settings (freshly owned copy)."""
        return self._complete_settings({})

    @staticmethod
    def _validate_stored_settings(settings: Any) -> dict[str, Any]:
        """Validate persisted settings: the public wire contract plus detected fields."""
        return StoredSettings.model_validate(settings).to_update_dict()

    @staticmethod
    def _complete_settings(override: dict[str, Any]) -> JsonObject:
        """The canonical document: ``SettingsDocument`` dumped by alias, the JSON form runtime overlays merge into."""
        merged = merge_settings_objects(DEFAULT_SETTINGS, override)
        return SettingsDocument.model_validate(merged).model_dump(mode="python", by_alias=True)
