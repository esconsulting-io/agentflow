"""Tenant settings API endpoints — brand assets and per-agent display
overrides that live on ``tenant_config``.

Exposes:
- Brand-asset URLs (``website_url``, ``favicon_url``, ``logo_url``, ``icon_url``)
- Per-agent display-name overrides (``agent_display_names`` JSONB map),
  with one endpoint per agent_name so admins can rename a single agent
  without round-tripping the full map.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field, field_validator

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.knowledge.sources.url_safety import UnsafeUrlError, normalize_user_url
from framework.services.tenant_config_service import (
    get_agent_display_name_overrides,
    get_brand_assets,
    set_agent_display_name_override,
    update_brand_assets,
)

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


# --- Per-agent display-name overrides ---------------------------------------


class AgentDisplayNameOverridesResponse(BaseModel):
    """Full per-tenant override map. Empty when no overrides are set."""

    overrides: dict[str, str] = Field(default_factory=dict)


class AgentDisplayNameOverrideResponse(BaseModel):
    """Single-agent view: the override (or ``None``) for ``agent_name``."""

    agent_name: str
    display_name: str | None = None


class AgentDisplayNameOverrideRequest(BaseModel):
    """Set/clear a single agent's display-name override.

    ``display_name=None`` or empty string clears the override so the
    resolver falls back to the decorator label.
    """

    display_name: str | None = Field(default=None, max_length=255)

    @field_validator("display_name", mode="before")
    @classmethod
    def _coerce_blank_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value


@router.get(
    "/tenant/agent-display-names",
    summary="Get all per-tenant agent display-name overrides",
    response_model=AgentDisplayNameOverridesResponse,
    dependencies=[Depends(get_current_user)],
)
async def list_tenant_agent_display_names() -> AgentDisplayNameOverridesResponse:
    return AgentDisplayNameOverridesResponse(overrides=await get_agent_display_name_overrides())


@router.get(
    "/tenant/agent-display-names/{agent_name}",
    summary="Get the per-tenant display-name override for a single agent",
    response_model=AgentDisplayNameOverrideResponse,
    dependencies=[Depends(get_current_user)],
)
async def get_tenant_agent_display_name(
    agent_name: str = Path(..., min_length=1, max_length=255, description="Agent class name"),
) -> AgentDisplayNameOverrideResponse:
    overrides = await get_agent_display_name_overrides()
    return AgentDisplayNameOverrideResponse(
        agent_name=agent_name,
        display_name=overrides.get(agent_name),
    )


@router.put(
    "/tenant/agent-display-names/{agent_name}",
    summary="Set or clear the per-tenant display-name override for a single agent",
    response_model=AgentDisplayNameOverrideResponse,
)
async def put_tenant_agent_display_name(
    request: AgentDisplayNameOverrideRequest,
    agent_name: str = Path(..., min_length=1, max_length=255, description="Agent class name"),
    current_user: Auth0User = Depends(get_current_user),
) -> AgentDisplayNameOverrideResponse:
    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required for agent display-name changes."
    )
    try:
        updated = await set_agent_display_name_override(
            agent_name,
            request.display_name,
            updated_by=current_user.auth0_user_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return AgentDisplayNameOverrideResponse(
        agent_name=agent_name,
        display_name=updated.get(agent_name),
    )
