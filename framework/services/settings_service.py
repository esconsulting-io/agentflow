"""
Settings service for application and user settings.
"""

import asyncio
from collections.abc import Mapping
from typing import Any

from pydantic import Field, ValidationError, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import settings as app_settings
from framework.content_sources.registry import extension_registry
from framework.database.connection import get_database, require_current_tenant
from framework.database.user_settings_store import UserSettingsStore
from framework.logging.enhanced_logger import get_logger
from framework.models.settings_patch import SettingsPatch, _SettingsSectionPatch
from framework.models.stored_settings import StoredSettings
from framework.personalization import (
    DETECTED_TIMEZONE_FIELD,
    validate_stored_personalization,
    validate_timezone,
)
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache, invalidate_user_prompt_block_cache
from framework.security.redaction import exception_log_data
from framework.services.tenant_config_service import get_tenant_chat_settings, update_tenant_chat_settings
from framework.utils.async_tasks import fire_and_forget
from framework.utils.json_types import JsonObject
from framework.utils.settings_merge import merge_settings_objects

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


class SettingsService:
    """Manage chat settings at the ownership scope selected by installed extensions."""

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

    async def update_settings(
        self, user_id: str, settings: SettingsPatch, *, is_tenant_admin: bool = False
    ) -> JsonObject:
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
            await update_tenant_chat_settings(incoming_settings, updated_by=user_id)
            invalidate_tenant_prompt_block_cache(tenant)
            return await self.get_settings(user_id)
        try:
            store = await get_user_settings_store()
            updated = await store.upsert_user_settings(
                user_id,
                incoming_settings,
                validate_merged=self._validate_stored_settings,
            )
        except ValidationError:
            raise
        except Exception as e:
            # In dev mode, just return merged settings without persisting
            if app_settings.DEV_AUTH_BYPASS:
                logger.warning(
                    "Dev mode: returning merged settings without persisting",
                    event="settings.update.dev_unpersisted",
                    data={"user_id": user_id, **exception_log_data(e)},
                )
                merged = self._complete_settings(incoming_settings)
            else:
                logger.error(
                    "Error updating user settings",
                    event="settings.update_failed",
                    data={"user_id": user_id, **exception_log_data(e)},
                )
                raise
        else:
            merged = self._complete_settings(updated.settings)

        # Prompt-block invalidation is best-effort after the durable settings
        # write; a bad cache-context value must not turn a successful update
        # into an apparent database failure.
        try:
            invalidate_user_prompt_block_cache(tenant_id=tenant, user_id=user_id)
        except ValueError as e:
            logger.warning(
                "Failed to invalidate prompt-block cache",
                event="settings.prompt_block_cache.invalidate_failed",
                data={"user_id": user_id, **exception_log_data(e)},
            )

        return merged

    async def reset_settings(self, user_id: str, *, is_tenant_admin: bool = False) -> JsonObject:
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
            return await self.get_settings(user_id)
        store = await get_user_settings_store()
        await store.replace_user_settings(user_id, {})

        merged = self._complete_settings({})

        # Best-effort prompt-block invalidation; see update_settings.
        try:
            invalidate_user_prompt_block_cache(tenant_id=tenant, user_id=user_id)
        except ValueError as e:
            logger.warning(
                "Failed to invalidate prompt-block cache",
                event="settings.prompt_block_cache.invalidate_failed",
                data={"user_id": user_id, **exception_log_data(e)},
            )

        return merged

    async def resolve_user_timezone(
        self,
        user_id: str,
        *,
        client_timezone: str | None = None,
        user_settings: Mapping[str, Any] | None = None,
    ) -> str | None:
        """Resolve a user's effective timezone: the request's own, then the stored one, then none.

        The single core answer to "what timezone is this user in", for request
        preparation and for extensions alike. There is no UTC default: when
        neither the request nor the stored settings know, the caller gets
        ``None`` and renders no timezone at all.

        A request carrying its own ``client_timezone`` wins and short-circuits
        before any settings read. Callers that already hold the merged document
        pass it as ``user_settings`` so the stored branch costs no second read.
        """
        if client_timezone is not None:
            validated_timezone = validate_timezone(client_timezone, field_name="client_timezone")
            if validated_timezone:
                return validated_timezone
        settings = user_settings if user_settings is not None else await self.get_settings(user_id)
        return settings["personalization"][DETECTED_TIMEZONE_FIELD] or None

    def capture_client_timezone(
        self,
        user_id: str,
        *,
        client_timezone: str | None,
        user_settings: Mapping[str, Any],
    ) -> asyncio.Task[None] | None:
        """Record the client timezone an authenticated request carried.

        Returns the scheduled write task, or ``None`` when there is nothing to
        store: no client timezone, one that is not a valid IANA name, or the one
        the user already has. ``user_settings`` is the merged document the caller
        already loaded, so the unchanged steady state costs one string
        comparison. The durable write is scheduled off the request's hot path
        because no caller reads it back within that request.
        """
        if not client_timezone or not client_timezone.strip():
            return None
        # Compare before validating: a stored value is already a validated IANA
        # name, so an unchanged timezone never reaches ``zoneinfo``.
        if user_settings["personalization"][DETECTED_TIMEZONE_FIELD] == client_timezone:
            return None
        try:
            validate_timezone(client_timezone)
        except ValueError:
            logger.debug(f"Ignoring invalid client timezone {client_timezone!r} for {user_id}")
            return None

        return fire_and_forget(
            self._store_detected_timezone(user_id, client_timezone),
            description="detected user timezone",
        )

    async def _store_detected_timezone(self, user_id: str, client_timezone: str) -> None:
        """Persist the detected timezone through the ordinary settings write.

        The detected zone is always user-owned, including installations with
        shared chat settings. The ordinary locked upsert preserves other fields;
        only the authenticated user's prompt cache is invalidated.
        """
        tenant = self._require_tenant_context("capture_client_timezone")
        store = await get_user_settings_store()
        await store.upsert_user_settings(
            user_id,
            {"personalization": {DETECTED_TIMEZONE_FIELD: client_timezone}},
            validate_merged=self._validate_stored_settings,
        )
        invalidate_user_prompt_block_cache(tenant_id=tenant, user_id=user_id)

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


# Stateless; one instance serves the process.
_settings_service = SettingsService()


async def get_settings_service() -> SettingsService:
    """Get global settings service instance."""
    return _settings_service
