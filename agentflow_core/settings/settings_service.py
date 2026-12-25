"""
Settings service for application and user settings.
"""

import asyncio
from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError

from agentflow_core.config.settings import settings as app_settings
from agentflow_core.content_sources.registry import extension_registry
from agentflow_core.models.settings_patch import SettingsPatch
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.personalization import (
    DETECTED_TIMEZONE_FIELD,
    validate_timezone,
)
from agentflow_core.prompts.block_registry import (
    invalidate_tenant_prompt_block_cache,
    invalidate_user_prompt_block_cache,
)
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.settings import reader
from agentflow_core.settings.tenant_config_service import update_tenant_chat_settings
from agentflow_core.utils.async_tasks import fire_and_forget
from agentflow_core.utils.json_types import JsonObject

logger = get_logger()


class SettingsService(reader.SettingsReader):
    """Manage chat settings at the ownership scope selected by installed extensions."""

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
            store = await reader.get_user_settings_store()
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
        store = await reader.get_user_settings_store()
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
        store = await reader.get_user_settings_store()
        await store.upsert_user_settings(
            user_id,
            {"personalization": {DETECTED_TIMEZONE_FIELD: client_timezone}},
            validate_merged=self._validate_stored_settings,
        )
        invalidate_user_prompt_block_cache(tenant_id=tenant, user_id=user_id)


# Stateless; one instance serves the process.
_settings_service = SettingsService()


async def get_settings_service() -> SettingsService:
    """Get global settings service instance."""
    return _settings_service
