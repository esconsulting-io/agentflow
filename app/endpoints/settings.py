"""
Settings API endpoints for user preferences.

Provides endpoints for:
- Getting user settings (defaults + user overrides)
- Updating user-level settings
- Resetting user settings to defaults
"""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, field_validator

from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.logging.enhanced_logger import get_logger
from framework.services.settings_service import get_settings_service, normalize_model_settings

logger = get_logger()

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
    def validate_model_settings(cls, settings: dict[str, Any]) -> dict[str, Any]:
        model_settings = settings.get("model")
        if model_settings is None:
            return settings
        if not isinstance(model_settings, dict):
            raise ValueError("'settings.model' must be an object")
        normalized = dict(settings)
        normalized["model"] = normalize_model_settings(model_settings, strict=True)
        return normalized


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

    try:
        settings = await settings_service.get_settings(user_id=current_user.auth0_user_id)
        return SettingsResponse(
            settings=settings,
            auth0_user_id=current_user.auth0_user_id,
            tenant_name=current_user.tenant_name,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting settings: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to retrieve settings"
        ) from e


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

    try:
        updated_settings = await settings_service.update_user_settings(
            user_id=current_user.auth0_user_id, settings=request.settings
        )

        return SettingsResponse(
            settings=updated_settings, auth0_user_id=current_user.auth0_user_id, tenant_name=current_user.tenant_name
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating user settings: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to update settings"
        ) from e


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

    try:
        reset_settings = await settings_service.reset_user_settings(user_id=current_user.auth0_user_id)

        return SettingsResponse(
            settings=reset_settings, auth0_user_id=current_user.auth0_user_id, tenant_name=current_user.tenant_name
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error resetting user settings: {e}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to reset settings") from e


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

    try:
        settings = settings_service.get_default_settings()
        return SettingsResponse(settings=settings)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting default settings: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to retrieve default settings"
        ) from e
