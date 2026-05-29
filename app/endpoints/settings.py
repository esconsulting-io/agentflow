"""
Settings API endpoints for user preferences.

Provides endpoints for:
- Getting user settings (defaults + user overrides)
- Updating user-level settings
- Resetting user settings to defaults
"""

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, field_validator

from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.personalization import validate_personalization_update
from framework.services.settings_service import get_settings_service, normalize_model_settings, validate_tool_settings

# Router for settings endpoints
router = APIRouter(prefix="/settings", tags=["Settings"])


class SettingsResponse(BaseModel):
    """Response model for settings."""

    settings: dict[str, Any]
    auth0_user_id: str | None = None
    tenant_name: str | None = None


class SettingsUpdateRequest(BaseModel):
    """Request model for updating settings."""

    settings: dict[str, Any]

    @field_validator("settings")
    @classmethod
    def validate_settings(cls, settings: dict[str, Any]) -> dict[str, Any]:
        validated = dict(settings)
        model_settings = settings.get("model")
        if model_settings is not None:
            if not isinstance(model_settings, dict):
                raise ValueError("'settings.model' must be an object")
            validated["model"] = normalize_model_settings(model_settings, strict=True)

        personalization = settings.get("personalization")
        if personalization is not None:
            validated["personalization"] = validate_personalization_update(personalization)

        tool_settings = settings.get("tools")
        if tool_settings is not None:
            if not isinstance(tool_settings, dict):
                raise ValueError("'settings.tools' must be an object")
            validated["tools"] = validate_tool_settings(tool_settings)

        return validated


@router.get("", response_model=SettingsResponse)
async def get_settings(
    current_user: Auth0User = Depends(get_current_user),
) -> SettingsResponse:
    """
    Get settings for the authenticated user.

    Returns defaults + user overrides.
    Requires authentication.

    Args:
        current_user: Authenticated user from JWT token

    Returns:
        SettingsResponse with user's settings
    """
    settings_service = await get_settings_service()

    settings = await settings_service.get_settings(user_id=current_user.auth0_user_id)
    return SettingsResponse(
        settings=settings,
        auth0_user_id=current_user.auth0_user_id,
        tenant_name=current_user.tenant_name,
    )


@router.patch("", response_model=SettingsResponse)
async def update_settings(
    request: SettingsUpdateRequest,
    current_user: Auth0User = Depends(get_current_user),
) -> SettingsResponse:
    """
    Update user-level settings (partial update supported).

    Merges provided settings with existing user settings.
    Only updates the fields provided in the request.

    Args:
        request: Settings update request with partial or complete settings
        current_user: Authenticated user from JWT token

    Returns:
        SettingsResponse with updated settings
    """
    settings_service = await get_settings_service()

    updated_settings = await settings_service.update_user_settings(
        user_id=current_user.auth0_user_id, settings=request.settings
    )

    return SettingsResponse(
        settings=updated_settings, auth0_user_id=current_user.auth0_user_id, tenant_name=current_user.tenant_name
    )


@router.post("/reset", response_model=SettingsResponse)
async def reset_settings(
    current_user: Auth0User = Depends(get_current_user),
) -> SettingsResponse:
    """
    Reset user settings to defaults.

    Removes all user-level overrides, returning to application defaults.

    Args:
        current_user: Authenticated user from JWT token

    Returns:
        SettingsResponse with default settings
    """
    settings_service = await get_settings_service()

    reset_settings = await settings_service.reset_user_settings(user_id=current_user.auth0_user_id)

    return SettingsResponse(
        settings=reset_settings, auth0_user_id=current_user.auth0_user_id, tenant_name=current_user.tenant_name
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
    return SettingsResponse(settings=settings)
