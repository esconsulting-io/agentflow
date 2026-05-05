"""Tenant settings API endpoints — brand assets that live on ``tenant_config``.

Today this exposes the four brand-asset URLs (``website_url``, ``favicon_url``,
``logo_url``, ``icon_url``). Future tenant-level settings can land here.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, field_validator

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.knowledge.sources.url_safety import UnsafeUrlError, normalize_user_url
from framework.services.tenant_config_service import get_brand_assets, update_brand_assets

router = APIRouter(tags=["tenant"])


class TenantBrandAssets(BaseModel):
    """Partial update payload. Bare hostnames are auto-https'd before SSRF check."""

    website_url: str | None = None
    favicon_url: str | None = None
    logo_url: str | None = None
    icon_url: str | None = None

    @field_validator("website_url", "favicon_url", "logo_url", "icon_url", mode="before")
    @classmethod
    def _coerce_url(cls, value: object) -> object:
        if value is None or isinstance(value, str):
            return normalize_user_url(value)  # type: ignore[arg-type]
        return value


class TenantBrandAssetsResponse(BaseModel):
    website_url: str | None = None
    favicon_url: str | None = None
    logo_url: str | None = None
    icon_url: str | None = None


@router.get(
    "/tenant/brand-assets",
    summary="Get tenant brand asset URLs",
    response_model=TenantBrandAssetsResponse,
    dependencies=[Depends(get_current_user)],
)
async def get_tenant_brand_assets() -> TenantBrandAssetsResponse:
    return TenantBrandAssetsResponse(**await get_brand_assets())


@router.put(
    "/tenant/brand-assets",
    summary="Update tenant brand asset URLs (partial)",
    response_model=TenantBrandAssetsResponse,
)
async def put_tenant_brand_assets(
    request: TenantBrandAssets,
    current_user: Auth0User = Depends(get_current_user),
) -> TenantBrandAssetsResponse:
    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required for brand-asset changes."
    )

    fields = request.model_dump(exclude_unset=True)

    try:
        result = await update_brand_assets(fields, updated_by=current_user.auth0_user_id)
    except UnsafeUrlError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    return TenantBrandAssetsResponse(**result)
