"""Tenant settings API endpoints for settings that live on ``tenant_config``.

Exposes:
- Brand-asset URLs (``website_url``, ``favicon_url``, ``logo_url``, ``icon_url``)
- The tenant LLM service-tier override
- The tenant web search provider selection
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, field_validator

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import TENANT_ADMIN, authorize, scope_or_tenant_admin
from agentflow_core.app.endpoints.principal_guards import BRANDING_WRITE_SCOPE
from agentflow_core.app.middleware.auth import get_current_principal, get_current_user
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.error_codes import ErrorCode
from agentflow_core.first_party.brand.assets import update_brand_assets
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.integrations.web_search import (
    WebSearchProviderUnresolved,
    resolve_web_search_provider,
)
from agentflow_core.llm.service_tier import set_tenant_service_tier as bind_tenant_service_tier
from agentflow_core.provider_catalog.web_search import validate_web_search_provider
from agentflow_core.security.url_safety import UnsafeUrlError, normalize_user_url
from agentflow_core.settings.tenant_config_service import (
    get_tenant_service_tier,
    set_tenant_service_tier,
    set_tenant_web_search_provider,
)
from agentflow_core.settings.tenant_config_store import get_brand_assets
from agentflow_core.settings.tenant_web_search import get_tenant_web_search_provider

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


class TenantWebSearchProviderUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    web_search_provider: str | None = None

    @field_validator("web_search_provider", mode="before")
    @classmethod
    def _blank_string_clears_provider(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator("web_search_provider")
    @classmethod
    def _known_provider(cls, value: str | None) -> str | None:
        return validate_web_search_provider(value)


class TenantWebSearchProviderResponse(BaseModel):
    """The stored selection, and the provider searches will use or why none can be used."""

    web_search_provider: str | None
    resolved_web_search_provider: str | None
    resolution_error: str | None


async def _web_search_provider_response(stored: str | None) -> TenantWebSearchProviderResponse:
    try:
        resolved = await resolve_web_search_provider(stored, tenant_id=get_current_tenant())
    except WebSearchProviderUnresolved as exc:
        return TenantWebSearchProviderResponse(
            web_search_provider=stored, resolved_web_search_provider=None, resolution_error=str(exc)
        )
    return TenantWebSearchProviderResponse(
        web_search_provider=stored, resolved_web_search_provider=resolved, resolution_error=None
    )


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
    current_user: AuthenticatedPrincipal = authorize(
        scope_or_tenant_admin(BRANDING_WRITE_SCOPE),
        detail="Tenant admin permission required for brand-asset changes.",
        principal=Depends(get_current_principal),
    ),
) -> TenantBrandAssetsResponse:
    fields = request.model_dump(exclude_unset=True)

    try:
        result = await update_brand_assets(fields, updated_by=current_user.user_id)
    except UnsafeUrlError as exc:
        raise ApiError(400, ErrorCode.BRAND_ASSETS_INVALID, str(exc)) from None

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
    current_user: AuthenticatedPrincipal = authorize(
        TENANT_ADMIN, detail="Tenant admin permission required for service-tier changes."
    ),
) -> TenantServiceTierResponse:
    stored = await set_tenant_service_tier(request.service_tier, updated_by=current_user.user_id)
    bind_tenant_service_tier(stored)
    return TenantServiceTierResponse(service_tier=stored)


@router.get(
    "/tenant/web-search-provider",
    summary="Get the tenant's selected web search provider",
    response_model=TenantWebSearchProviderResponse,
    dependencies=[Depends(get_current_user)],
)
async def get_tenant_web_search_provider_setting() -> TenantWebSearchProviderResponse:
    return await _web_search_provider_response(await get_tenant_web_search_provider())


@router.put(
    "/tenant/web-search-provider",
    summary="Select the tenant's web search provider",
    response_model=TenantWebSearchProviderResponse,
)
async def put_tenant_web_search_provider_setting(
    request: TenantWebSearchProviderUpdate,
    current_user: AuthenticatedPrincipal = authorize(
        TENANT_ADMIN, detail="Tenant admin permission required for web search provider changes."
    ),
) -> TenantWebSearchProviderResponse:
    stored = await set_tenant_web_search_provider(request.web_search_provider, updated_by=current_user.user_id)
    return await _web_search_provider_response(stored)
