"""Tenant settings API endpoints — brand assets and per-agent display
overrides that live on ``tenant_config``.

Exposes:
- Brand-asset URLs (``website_url``, ``favicon_url``, ``logo_url``, ``icon_url``)
- Per-agent display-name overrides (``agent_display_names`` JSONB map),
  with id-based settings endpoints for admin-facing updates.
"""

from __future__ import annotations

from typing import Literal, Protocol

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.endpoints.principal_guards import (
    AGENT_IDENTITY_WRITE_SCOPE,
    BRANDING_WRITE_SCOPE,
    require_tenant_admin_principal,
    require_tenant_scope_or_admin_principal,
)
from app.endpoints.shared import get_agent_registry
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal, get_current_user
from framework.agents.database_registry import AgentDisplayNameRecord
from framework.agents.display_name import resolve_agent_display_name
from framework.agents.registry_errors import DATABASE_UNAVAILABLE_ERRORS, AgentRegistryUnavailable
from framework.database.connection import get_current_tenant, get_database
from framework.knowledge.sources.url_safety import UnsafeUrlError, normalize_user_url
from framework.llm.service_tier import set_tenant_service_tier as bind_tenant_service_tier
from framework.services.tenant_config_service import (
    get_agent_display_name_overrides,
    get_brand_assets,
    get_tenant_service_tier,
    set_agent_display_name_override,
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


# --- Per-agent display-name overrides ---------------------------------------


class AgentDisplayNameSource(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def label(self) -> str | None: ...


class TenantAgentDisplayNameUpdateRequest(BaseModel):
    """Set/clear a single agent's display-name override.

    ``display_name=None`` or empty string clears the override so the
    resolver falls back to the decorator label.
    """

    display_name: str | None = Field(default=None, max_length=255)

    @field_validator("display_name", mode="before")
    @classmethod
    def _blank_string_clears_override(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value


class TenantAgentDisplayNameSetting(BaseModel):
    """Display-name settings for one agent."""

    id: str
    name: str
    default_display_name: str
    override_display_name: str | None = None


class TenantAgentDisplayNameSettingsResponse(BaseModel):
    """All per-agent display-name settings for this tenant."""

    agents: list[TenantAgentDisplayNameSetting] = Field(default_factory=list)


def _build_agent_display_name_setting(
    *,
    agent_id: str,
    agent: AgentDisplayNameSource,
    overrides: dict[str, str],
) -> TenantAgentDisplayNameSetting:
    agent_name = agent.name
    default_display_name = resolve_agent_display_name(
        name=agent_name,
        decorator_label=agent.label,
        tenant_override=None,
    )
    return TenantAgentDisplayNameSetting(
        id=agent_id,
        name=agent_name,
        default_display_name=default_display_name,
        override_display_name=overrides.get(agent_name),
    )


async def _get_display_name_database():
    """Report an unobtainable tenant database as the registry's retryable 503."""
    try:
        return await get_database()
    except DATABASE_UNAVAILABLE_ERRORS as exc:
        raise AgentRegistryUnavailable(
            "Agent registry could not list active agents.",
            tenant_key=get_current_tenant(),
            operation="list_active_agents",
        ) from exc


async def _get_active_agent_display_name(agent_id: str, *, session=None) -> AgentDisplayNameRecord:
    agent_configs = await get_agent_registry().list_active_agent_display_names(agent_id=agent_id, session=session)
    agent = next((config for config in agent_configs if config.id == agent_id), None)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent with ID '{agent_id}' not found")
    return agent


@router.get(
    "/tenant/agents/display-names",
    summary="Get per-agent display-name settings",
    response_model=TenantAgentDisplayNameSettingsResponse,
    dependencies=[Depends(get_current_user)],
)
async def list_tenant_agent_display_name_settings() -> TenantAgentDisplayNameSettingsResponse:
    db = await _get_display_name_database()
    async with db.async_session_factory() as session:
        agent_configs = await get_agent_registry().list_active_agent_display_names(session=session)
        overrides = await get_agent_display_name_overrides(session=session)

    settings: list[TenantAgentDisplayNameSetting] = []
    for agent in agent_configs:
        if agent.id is None:
            raise HTTPException(status_code=500, detail=f"Active agent '{agent.name}' has no ID.")
        settings.append(
            _build_agent_display_name_setting(
                agent_id=agent.id,
                agent=agent,
                overrides=overrides,
            )
        )
    return TenantAgentDisplayNameSettingsResponse(agents=settings)


@router.get(
    "/tenant/agents/{id}/display-name",
    summary="Get the display-name setting for one agent",
    response_model=TenantAgentDisplayNameSetting,
    dependencies=[Depends(get_current_user)],
)
async def get_tenant_agent_display_name_setting(
    id: str = Path(..., min_length=1, max_length=255, description="Agent ID"),
) -> TenantAgentDisplayNameSetting:
    db = await _get_display_name_database()
    async with db.async_session_factory() as session:
        agent = await _get_active_agent_display_name(id, session=session)
        overrides = await get_agent_display_name_overrides(session=session)
    return _build_agent_display_name_setting(
        agent_id=id,
        agent=agent,
        overrides=overrides,
    )


@router.put(
    "/tenant/agents/{id}/display-name",
    summary="Set or clear the per-tenant display-name override for one agent",
    description=f"Requires `{AGENT_IDENTITY_WRITE_SCOPE}` or tenant-admin authority.",
    response_model=TenantAgentDisplayNameSetting,
)
async def put_tenant_agent_display_name_setting(
    request: TenantAgentDisplayNameUpdateRequest,
    id: str = Path(..., min_length=1, max_length=255, description="Agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> TenantAgentDisplayNameSetting:
    await require_tenant_scope_or_admin_principal(
        current_user,
        required_scope=AGENT_IDENTITY_WRITE_SCOPE,
        detail="Tenant admin permission required for agent display-name changes.",
    )
    agent = await _get_active_agent_display_name(id)
    try:
        updated = await set_agent_display_name_override(
            agent.name,
            request.display_name,
            updated_by=current_user.user_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return _build_agent_display_name_setting(
        agent_id=id,
        agent=agent,
        overrides=updated,
    )
