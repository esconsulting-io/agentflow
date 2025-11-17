"""
Settings API endpoints for multi-tenant user preferences.

Provides endpoints for:
- Getting merged settings (tenant defaults + user overrides)
- Updating user-level settings
- Managing tenant-level defaults
- Resetting user settings to defaults
"""

from typing import Any
from fastapi import APIRouter, HTTPException, Depends, status
from pydantic import BaseModel

from framework.middleware.auth0_middleware import get_current_user, Auth0User
from framework.services.settings_service import get_settings_service
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Router for settings endpoints
# Note: Most endpoints require auth, but /defaults is public
router = APIRouter(
    prefix="/settings",
    tags=["Settings"]
)


class SettingsResponse(BaseModel):
    """Response model for settings."""
    
    settings: dict[str, Any]
    user_id: str | None = None
    tenant_id: str | None = None


class SettingsUpdateRequest(BaseModel):
    """Request model for updating settings."""
    
    settings: dict[str, Any]


class MessageResponse(BaseModel):
    """Simple message response."""
    
    message: str


@router.get("", response_model=SettingsResponse, dependencies=[Depends(get_current_user)])
async def get_settings(
    current_user: Auth0User = Depends(get_current_user)
) -> SettingsResponse:
    """
    Get merged settings for the authenticated user.
    
    Returns tenant defaults + user overrides.
    Requires authentication.
    
    Args:
        current_user: Authenticated user from JWT token
    
    Returns:
        SettingsResponse with merged settings
    """
    settings_service = await get_settings_service()
    
    try:
        settings = await settings_service.get_settings(
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_id
        )
        return SettingsResponse(
            settings=settings,
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_id
        )
            
    except Exception as e:
        logger.error(f"Error getting settings: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve settings"
        )


@router.patch("", response_model=SettingsResponse, dependencies=[Depends(get_current_user)])
async def update_settings(
    request: SettingsUpdateRequest,
    current_user: Auth0User = Depends(get_current_user)
) -> SettingsResponse:
    """
    Update user-level settings (partial update supported).
    
    Merges provided settings with existing user settings.
    Only updates the fields provided in the request.
    
    Args:
        request: Settings update request with partial or complete settings
        current_user: Authenticated user from JWT token
        
    Returns:
        SettingsResponse with updated merged settings
    """
    settings_service = await get_settings_service()
    
    try:
        updated_settings = await settings_service.update_user_settings(
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_id,
            settings=request.settings
        )
        
        return SettingsResponse(
            settings=updated_settings,
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_id
        )
        
    except Exception as e:
        logger.error(f"Error updating user settings: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update settings"
        )


@router.post("/reset", response_model=SettingsResponse, dependencies=[Depends(get_current_user)])
async def reset_settings(
    current_user: Auth0User = Depends(get_current_user)
) -> SettingsResponse:
    """
    Reset user settings to tenant defaults.
    
    Removes all user-level overrides, returning to tenant defaults.
    
    Args:
        current_user: Authenticated user from JWT token
        
    Returns:
        SettingsResponse with tenant default settings
    """
    settings_service = await get_settings_service()
    
    try:
        reset_settings = await settings_service.reset_user_settings(
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_id
        )
        
        return SettingsResponse(
            settings=reset_settings,
            user_id=current_user.user_id,
            tenant_id=current_user.tenant_id
        )
        
    except Exception as e:
        logger.error(f"Error resetting user settings: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to reset settings"
        )


@router.get("/tenant", response_model=SettingsResponse, dependencies=[Depends(get_current_user)])
async def get_tenant_settings(
    current_user: Auth0User = Depends(get_current_user)
) -> SettingsResponse:
    """
    Get tenant-level default settings.
    
    Returns tenant defaults without user overrides.
    
    Args:
        current_user: Authenticated user from JWT token
        
    Returns:
        SettingsResponse with tenant default settings
    """
    settings_service = await get_settings_service()
    
    try:
        # Get tenant settings directly from database
        from framework.database.connection import get_database
        db = await get_database()
        
        tenant_settings = await db.get_tenant_settings(current_user.tenant_id)
        
        if tenant_settings:
            settings = tenant_settings.settings
        else:
            settings = settings_service.get_default_settings()
        
        return SettingsResponse(
            settings=settings,
            tenant_id=current_user.tenant_id
        )
        
    except Exception as e:
        logger.error(f"Error getting tenant settings: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve tenant settings"
        )


@router.patch("/tenant", response_model=SettingsResponse, dependencies=[Depends(get_current_user)])
async def update_tenant_settings(
    request: SettingsUpdateRequest,
    current_user: Auth0User = Depends(get_current_user)
) -> SettingsResponse:
    """
    Update tenant-level default settings (admin only).
    
    WARNING: This endpoint should be restricted to tenant admins in production.
    Currently, any authenticated user in the tenant can update tenant settings.
    
    Args:
        request: Settings update request
        current_user: Authenticated user from JWT token
        
    Returns:
        SettingsResponse with updated tenant settings
    """
    settings_service = await get_settings_service()
    
    try:
        # TODO: Add admin permission check
        # For now, any authenticated user can update tenant settings
        
        updated_settings = await settings_service.update_tenant_settings(
            tenant_id=current_user.tenant_id,
            settings=request.settings
        )
        
        return SettingsResponse(
            settings=updated_settings,
            tenant_id=current_user.tenant_id
        )
        
    except Exception as e:
        logger.error(f"Error updating tenant settings: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update tenant settings"
        )


@router.get("/defaults", response_model=SettingsResponse)
async def get_default_settings() -> SettingsResponse:
    """
    Get application default settings.
    
    Returns the base default settings before any tenant or user overrides.
    This endpoint does not require authentication.
    
    Returns:
        SettingsResponse with application default settings
    """
    settings_service = await get_settings_service()
    
    try:
        settings = settings_service.get_default_settings()
        return SettingsResponse(settings=settings)
        
    except Exception as e:
        logger.error(f"Error getting default settings: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve default settings"
        )

