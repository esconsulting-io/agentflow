"""Tenant settings API endpoints for settings that live on ``tenant_config``.

Exposes:
- Brand-asset URLs (``website_url``, ``favicon_url``, ``logo_url``, ``icon_url``)
- The tenant LLM service-tier override
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, field_validator

from app.endpoints.principal_guards import (
    BRANDING_WRITE_SCOPE,
    require_tenant_admin_principal,
    require_tenant_scope_or_admin_principal,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal, get_current_user
from framework.knowledge.sources.url_safety import UnsafeUrlError, normalize_user_url
from framework.llm.service_tier import set_tenant_service_tier as bind_tenant_service_tier
from framework.services.tenant_config_service import (
    get_brand_assets,
    get_tenant_service_tier,
    set_tenant_service_tier,
    update_brand_assets,
)

router = APIRouter(tags=["tenant"])


class TenantBrandAssets(BaseModel):
    """Partial update payload. Bare hostnames are auto-https'd before SSRF check."""

    model_config = ConfigDict(extra="forbid")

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
    model_config = ConfigDict(extra="forbid")

    website_url: str | None = None
    favicon_url: str | None = None
    logo_url: str | None = None
    icon_url: str | None = None


class TenantServiceTierUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service_tier: Literal["auto", "default", "flex", "priority"] | None = None

    @field_validator("service_tier", mode="before")
    @classmethod
    def _blank_string_clears_tier(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value


class TenantServiceTierResponse(BaseModel):
    service_tier: Literal["auto", "default", "flex", "priority"] | None = None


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
    description=f"Requires `{BRANDING_WRITE_SCOPE}` or tenant-admin authority.",
    response_model=TenantBrandAssetsResponse,
)
async def put_tenant_brand_assets(
    request: TenantBrandAssets,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> TenantBrandAssetsResponse:
    await require_tenant_scope_or_admin_principal(
        current_user,
        required_scope=BRANDING_WRITE_SCOPE,
        detail="Tenant admin permission required for brand-asset changes.",
    )

    fields = request.model_dump(exclude_unset=True)

    try:
        result = await update_brand_assets(fields, updated_by=current_user.user_id)
    except UnsafeUrlError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    return TenantBrandAssetsResponse(**result)


@router.get(
    "/tenant/service-tier",
    summary="Get tenant LLM service-tier override",
    response_model=TenantServiceTierResponse,
    dependencies=[Depends(get_current_user)],
)
async def get_tenant_service_tier_setting() -> TenantServiceTierResponse:
    return TenantServiceTierResponse(service_tier=await get_tenant_service_tier())


@router.put(
    "/tenant/service-tier",
    summary="Update tenant LLM service-tier override",
    response_model=TenantServiceTierResponse,
)
async def put_tenant_service_tier_setting(
    request: TenantServiceTierUpdate,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> TenantServiceTierResponse:
    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required for service-tier changes."
    )
    stored = await set_tenant_service_tier(request.service_tier, updated_by=current_user.user_id)
    bind_tenant_service_tier(stored)
    return TenantServiceTierResponse(service_tier=stored)
