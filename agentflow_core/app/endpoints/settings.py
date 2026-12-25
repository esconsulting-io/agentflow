"""
Settings API endpoints for chat preferences at the configured ownership scope.

Provides endpoints for:
- Reading defaults plus user or shared tenant overrides
- Updating and resetting settings, with tenant-admin authority for shared writes
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict

from agentflow_core.app.authorization import RESOURCE_ACCESS, authorize
from agentflow_core.app.endpoints.principal_guards import require_tenant_admin_principal
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.content_sources.registry import extension_registry
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.settings_patch import SettingsPatch
from agentflow_core.settings.reader import SettingsDocument
from agentflow_core.settings.settings_service import get_settings_service

# Router for settings endpoints
router = APIRouter(prefix="/settings", tags=["Settings"])


async def _authorize_shared_write(current_user: AuthenticatedPrincipal) -> bool:
    if not extension_registry.uses_tenant_chat_settings():
        return False
    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required for shared chat settings."
    )
    return True


def _settings_user_id(current_user: AuthenticatedPrincipal) -> str | None:
    return None if extension_registry.uses_tenant_chat_settings() else current_user.user_id


class SettingsResponse(BaseModel):
    """Response model for settings."""

    settings: SettingsDocument
    user_id: str | None
    tenant_name: str | None


class SettingsUpdateRequest(BaseModel):
    """Request model for updating settings."""

    model_config = ConfigDict(extra="forbid", strict=True)

    settings: SettingsPatch


@router.get("", response_model=SettingsResponse)
async def get_settings(
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    client_timezone: Annotated[
        str | None,
        Query(description="The caller's IANA timezone, recorded as personalization.detectedTimezone."),
    ] = None,
) -> SettingsResponse:
    """
    Get effective settings for the authenticated user's tenant and ownership scope.

    Returns defaults plus user overrides, or shared tenant overrides when enabled by an extension.
    Requires authentication.

    Clients load settings on login before any chat turn, so this is where the
    caller's timezone is first recorded. ``client_timezone`` is optional and
    advisory: an empty or non-IANA value is ignored rather than rejected, so a
    bootstrap read never fails over it, and it is stored only when it differs
    from what the user already has.

    Args:
        client_timezone: Optional IANA timezone the client is running in
        current_user: Authenticated user from JWT token

    Returns:
        SettingsResponse with user's settings
    """
    settings_service = await get_settings_service()

    settings = await settings_service.get_settings(user_id=current_user.user_id)
    settings_service.capture_client_timezone(
        current_user.user_id,
        client_timezone=client_timezone,
        user_settings=settings,
    )
    return SettingsResponse(
        settings=SettingsDocument.model_validate(settings),
        user_id=_settings_user_id(current_user),
        tenant_name=current_user.tenant_name,
    )


@router.patch("", response_model=SettingsResponse, dependencies=[authorize(RESOURCE_ACCESS)])
async def update_settings(
    request: SettingsUpdateRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> SettingsResponse:
    """
    Update settings at the configured ownership scope (partial update supported).

    Shared tenant settings require tenant-admin authority. User mode only changes the caller's settings.
    Only updates the fields provided in the request.

    Args:
        request: Settings update request with partial or complete settings
        current_user: Authenticated user from JWT token

    Returns:
        SettingsResponse with updated settings
    """
    is_tenant_admin = await _authorize_shared_write(current_user)
    settings_service = await get_settings_service()

    updated_settings = await settings_service.update_settings(
        user_id=current_user.user_id,
        settings=request.settings,
        is_tenant_admin=is_tenant_admin,
    )

    return SettingsResponse(
        settings=SettingsDocument.model_validate(updated_settings),
        user_id=_settings_user_id(current_user),
        tenant_name=current_user.tenant_name,
    )


@router.post("/reset", response_model=SettingsResponse, dependencies=[authorize(RESOURCE_ACCESS)])
async def reset_settings(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> SettingsResponse:
    """
    Reset settings at the configured ownership scope to defaults.

    Shared tenant resets require tenant-admin authority and affect all users in the tenant.

    Args:
        current_user: Authenticated user from JWT token

    Returns:
        SettingsResponse with default settings
    """
    is_tenant_admin = await _authorize_shared_write(current_user)
    settings_service = await get_settings_service()

    reset_settings = await settings_service.reset_settings(
        user_id=current_user.user_id, is_tenant_admin=is_tenant_admin
    )

    return SettingsResponse(
        settings=SettingsDocument.model_validate(reset_settings),
        user_id=_settings_user_id(current_user),
        tenant_name=current_user.tenant_name,
    )


@router.get("/defaults", response_model=SettingsResponse)
async def get_default_settings() -> SettingsResponse:
    """
    Get application default settings.

    Returns the base default settings before any user overrides.
    This endpoint does not require authentication.

    Returns:
        SettingsResponse with application default settings
    """
    settings_service = await get_settings_service()

    settings = settings_service.get_default_settings()
    return SettingsResponse(settings=SettingsDocument.model_validate(settings), user_id=None, tenant_name=None)
