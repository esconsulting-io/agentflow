"""
Settings service for application and user settings.
"""

import asyncio
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import settings as app_settings
from framework.database.connection import get_current_tenant, get_database
from framework.extensions.registry import extension_registry
from framework.logging.enhanced_logger import get_logger
from framework.personalization import (
    DEFAULT_PERSONALIZATION,
    DETECTED_TIMEZONE_FIELD,
    validate_personalization_update,
    validate_stored_personalization,
    validate_timezone,
)
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache, invalidate_user_prompt_block_cache
from framework.services.chat_background_css import validate_chat_background_css
from framework.services.tenant_config_service import get_tenant_chat_settings, update_tenant_chat_settings
from framework.utils.async_tasks import fire_and_forget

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


class StoredPersonalizationSettings(PersonalizationSettingsPatch):
    """The persisted personalization section: writable fields plus detected ones.

    ``detectedTimezone`` is recorded from the client timezone a request carries,
    so it is readable but not writable through the settings PATCH.
    """

    detected_timezone: str = Field(default="", alias=DETECTED_TIMEZONE_FIELD)

    @model_validator(mode="before")
    @classmethod
    def validate_personalization(cls, value: Any) -> Any:
        return validate_stored_personalization(value)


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
    detected_timezone: str = Field(alias=DETECTED_TIMEZONE_FIELD)

    @model_validator(mode="before")
    @classmethod
    def validate_personalization(cls, value: Any) -> Any:
        return validate_stored_personalization(value)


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


class StoredSettings(SettingsPatch):
    """The persisted settings document: everything a PATCH may set, plus the
    server-detected fields only the server writes."""

    personalization: StoredPersonalizationSettings = Field(default_factory=StoredPersonalizationSettings)


DEFAULT_SETTINGS = StoredSettings().model_dump(mode="python", by_alias=True)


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
            merged = self._complete_settings(self._validate_stored_settings(tenant_settings))
            db = await get_database()
            user_settings = (
                await db.get_user_settings(user_id)
                if session is None
                else await db.get_user_settings(user_id, session=session)
            )
            user_override = self._validate_stored_settings(user_settings.settings if user_settings else {})
            detected = self._complete_settings(user_override)["personalization"][DETECTED_TIMEZONE_FIELD]
            merged["personalization"][DETECTED_TIMEZONE_FIELD] = detected
            return merged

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
            await update_tenant_chat_settings(incoming_settings, updated_by=user_id)
            invalidate_tenant_prompt_block_cache(tenant)
            return await self.get_settings(user_id)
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
            return await self.get_settings(user_id)
        db = await get_database()
        await db.replace_user_settings(user_id, {})

        merged = self._complete_settings({})

        # Best-effort prompt-block invalidation; see update_settings.
        try:
            invalidate_user_prompt_block_cache(tenant_id=tenant, user_id=user_id)
        except ValueError as e:
            logger.warning(f"Failed to invalidate prompt-block cache for {user_id}: {e}")

        return merged

    async def resolve_user_timezone(
        self,
        user_id: str,
        *,
        client_timezone: str | None = None,
        user_settings: dict[str, Any] | None = None,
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
        user_settings: dict[str, Any],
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
        db = await get_database()
        await db.upsert_user_settings(
            user_id,
            {"personalization": {DETECTED_TIMEZONE_FIELD: client_timezone}},
            validate_merged=self._validate_stored_settings,
        )
        invalidate_user_prompt_block_cache(tenant_id=tenant, user_id=user_id)

    def get_default_settings(self) -> dict[str, Any]:
        """Get default application settings (freshly owned copy)."""
        return self._complete_settings({})

    @staticmethod
    def _validate_stored_settings(settings: Any) -> dict[str, Any]:
        """Validate persisted settings: the public wire contract plus detected fields."""
        return StoredSettings.model_validate(settings).to_update_dict()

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
