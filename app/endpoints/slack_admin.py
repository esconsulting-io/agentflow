"""Tenant-admin Slack integration control plane."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.middleware.auth0_middleware import Auth0User, get_current_principal
from config.settings import settings
from framework.database.migration_models import SlackInstallation, SlackUserLink
from framework.services.slack_integration_service import (
    SlackInstallationNotFoundError,
    get_slack_integration_service,
)

router = APIRouter(prefix="/admin/slack", tags=["admin-slack"])


async def _require_slack_admin(current_user: Auth0User = Depends(get_current_principal)) -> Auth0User:
    await require_tenant_admin_principal(
        current_user,
        detail="Tenant admin permission required for Slack integration settings.",
    )
    return current_user


def _configured(value: str | None) -> bool:
    return bool(value and value.strip())


class SlackSettingsResponse(BaseModel):
    client_id_configured: bool
    client_secret_configured: bool
    signing_secret_configured: bool
    app_token_configured: bool
    socket_mode_enabled: bool
    redirect_uri: str | None = None
    bot_scopes: str | None = None
    user_scopes: str | None = None
    default_agent_ref: str


class SlackOAuthInstallUrlResponse(BaseModel):
    install_url: str
    state: str


class SlackOAuthExchangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., min_length=1, max_length=1024)
    state: str = Field(..., min_length=1, max_length=512)
    redirect_uri: str | None = Field(default=None, max_length=2048)


class SaveSlackInstallationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_token: str = Field(..., min_length=1, max_length=4096)
    user_token: str | None = Field(default=None, max_length=4096)
    slack_team_name: str | None = Field(default=None, max_length=255)
    slack_enterprise_id: str | None = Field(default=None, max_length=64)
    slack_enterprise_name: str | None = Field(default=None, max_length=255)
    app_id: str | None = Field(default=None, max_length=64)
    bot_user_id: str | None = Field(default=None, max_length=64)
    installed_by_slack_user_id: str | None = Field(default=None, max_length=64)
    bot_scopes: list[str] | str | None = None
    user_scopes: list[str] | str | None = None
    incoming_webhook: dict[str, Any] | None = None

    @field_validator("bot_scopes", "user_scopes")
    @classmethod
    def _validate_scope_list(cls, value: list[str] | str | None) -> list[str] | str | None:
        if value is None or isinstance(value, str):
            return value
        cleaned = [scope.strip() for scope in value if isinstance(scope, str) and scope.strip()]
        return cleaned


class SlackInstallationStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_enabled: bool


class SlackInstallationResponse(BaseModel):
    id: str
    slack_team_id: str
    slack_team_name: str | None = None
    slack_enterprise_id: str | None = None
    slack_enterprise_name: str | None = None
    app_id: str | None = None
    bot_user_id: str | None = None
    installed_by_slack_user_id: str | None = None
    installed_by_user_id: str | None = None
    bot_scopes: list[str] = Field(default_factory=list)
    user_scopes: list[str] = Field(default_factory=list)
    bot_token_fingerprint: str | None = None
    bot_token_last_four: str | None = None
    user_token_fingerprint: str | None = None
    user_token_last_four: str | None = None
    has_bot_token: bool
    has_user_token: bool
    is_enabled: bool


class SlackInstallationListResponse(BaseModel):
    installations: list[SlackInstallationResponse]


class SlackHealthResponse(BaseModel):
    status: str
    client_id_configured: bool
    client_secret_configured: bool
    app_token_configured: bool
    socket_mode_enabled: bool
    default_agent_ref: str
    installations_total: int
    installations_enabled: int


class SlackUserLinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slack_team_id: str = Field(..., min_length=1, max_length=64)
    slack_user_id: str = Field(..., min_length=1, max_length=64)
    auth0_user_id: str = Field(..., min_length=1, max_length=255)
    email: str | None = Field(default=None, max_length=320)
    display_name: str | None = Field(default=None, max_length=255)


class SlackUserLinkResponse(BaseModel):
    id: str
    slack_team_id: str
    slack_user_id: str
    auth0_user_id: str
    email: str | None = None
    display_name: str | None = None
    is_active: bool


class SlackUserLinkListResponse(BaseModel):
    user_links: list[SlackUserLinkResponse]


def _installation_response(installation: SlackInstallation) -> SlackInstallationResponse:
    return SlackInstallationResponse(
        id=str(installation.id),
        slack_team_id=installation.slack_team_id,
        slack_team_name=installation.slack_team_name,
        slack_enterprise_id=installation.slack_enterprise_id,
        slack_enterprise_name=installation.slack_enterprise_name,
        app_id=installation.app_id,
        bot_user_id=installation.bot_user_id,
        installed_by_slack_user_id=installation.installed_by_slack_user_id,
        installed_by_user_id=installation.installed_by_user_id,
        bot_scopes=list(installation.bot_scopes or []),
        user_scopes=list(installation.user_scopes or []),
        bot_token_fingerprint=installation.bot_token_fingerprint,
        bot_token_last_four=installation.bot_token_last_four,
        user_token_fingerprint=installation.user_token_fingerprint,
        user_token_last_four=installation.user_token_last_four,
        has_bot_token=bool(installation.encrypted_bot_token),
        has_user_token=bool(installation.encrypted_user_token),
        is_enabled=bool(installation.is_enabled),
    )


def _user_link_response(user_link: SlackUserLink) -> SlackUserLinkResponse:
    return SlackUserLinkResponse(
        id=str(user_link.id),
        slack_team_id=user_link.slack_team_id,
        slack_user_id=user_link.slack_user_id,
        auth0_user_id=user_link.auth0_user_id,
        email=user_link.email,
        display_name=user_link.display_name,
        is_active=bool(user_link.is_active),
    )


@router.get("/settings", response_model=SlackSettingsResponse)
async def get_slack_settings(
    _current_user: Auth0User = Depends(_require_slack_admin),
) -> SlackSettingsResponse:
    return SlackSettingsResponse(
        client_id_configured=_configured(settings.SLACK_CLIENT_ID),
        client_secret_configured=_configured(settings.SLACK_CLIENT_SECRET),
        signing_secret_configured=_configured(settings.SLACK_SIGNING_SECRET),
        app_token_configured=_configured(settings.SLACK_APP_TOKEN),
        socket_mode_enabled=settings.SLACK_SOCKET_MODE_ENABLED,
        redirect_uri=settings.SLACK_REDIRECT_URI,
        bot_scopes=settings.SLACK_BOT_SCOPES,
        user_scopes=settings.SLACK_USER_SCOPES,
        default_agent_ref=settings.SLACK_DEFAULT_AGENT_REF,
    )


@router.get("/health", response_model=SlackHealthResponse)
async def get_slack_health(
    current_user: Auth0User = Depends(_require_slack_admin),
) -> SlackHealthResponse:
    installations = await get_slack_integration_service().list_installations(
        tenant_id=current_user.tenant_name,
        include_disabled=True,
    )
    enabled_count = sum(1 for installation in installations if bool(installation.is_enabled))
    configured = _configured(settings.SLACK_CLIENT_ID) and _configured(settings.SLACK_CLIENT_SECRET)
    socket_ready = not settings.SLACK_SOCKET_MODE_ENABLED or _configured(settings.SLACK_APP_TOKEN)
    status = "ok" if configured and socket_ready else "misconfigured"
    return SlackHealthResponse(
        status=status,
        client_id_configured=_configured(settings.SLACK_CLIENT_ID),
        client_secret_configured=_configured(settings.SLACK_CLIENT_SECRET),
        app_token_configured=_configured(settings.SLACK_APP_TOKEN),
        socket_mode_enabled=settings.SLACK_SOCKET_MODE_ENABLED,
        default_agent_ref=settings.SLACK_DEFAULT_AGENT_REF,
        installations_total=len(installations),
        installations_enabled=enabled_count,
    )


@router.get("/oauth/install-url", response_model=SlackOAuthInstallUrlResponse)
async def get_slack_oauth_install_url(
    redirect_uri: str | None = Query(default=None, max_length=2048),
    current_user: Auth0User = Depends(_require_slack_admin),
) -> SlackOAuthInstallUrlResponse:
    service = get_slack_integration_service()
    try:
        resolved_state = await service.create_oauth_state(
            tenant_id=current_user.tenant_name,
            admin_user_id=current_user.auth0_user_id,
            redirect_uri=redirect_uri,
        )
        install_url = service.build_oauth_authorize_url(
            state=resolved_state,
            redirect_uri=redirect_uri,
        )
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return SlackOAuthInstallUrlResponse(install_url=install_url, state=resolved_state)


@router.post("/oauth/exchange", response_model=SlackInstallationResponse)
async def exchange_slack_oauth_code(
    request: SlackOAuthExchangeRequest,
    current_user: Auth0User = Depends(_require_slack_admin),
) -> SlackInstallationResponse:
    service = get_slack_integration_service()
    try:
        await service.consume_oauth_state(
            tenant_id=current_user.tenant_name,
            admin_user_id=current_user.auth0_user_id,
            state=request.state,
            redirect_uri=request.redirect_uri,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        installation = await service.exchange_oauth_code(
            tenant_id=current_user.tenant_name,
            code=request.code,
            redirect_uri=request.redirect_uri,
            installed_by_user_id=current_user.auth0_user_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return _installation_response(installation)


@router.get("/installations", response_model=SlackInstallationListResponse)
async def list_slack_installations(
    include_disabled: bool = False,
    current_user: Auth0User = Depends(_require_slack_admin),
) -> SlackInstallationListResponse:
    installations = await get_slack_integration_service().list_installations(
        tenant_id=current_user.tenant_name,
        include_disabled=include_disabled,
    )
    return SlackInstallationListResponse(installations=[_installation_response(row) for row in installations])


@router.put("/installations/{slack_team_id}", response_model=SlackInstallationResponse)
async def save_slack_installation(
    slack_team_id: str,
    request: SaveSlackInstallationRequest,
    current_user: Auth0User = Depends(_require_slack_admin),
) -> SlackInstallationResponse:
    try:
        installation = await get_slack_integration_service().save_installation(
            tenant_id=current_user.tenant_name,
            slack_team_id=slack_team_id,
            slack_team_name=request.slack_team_name,
            slack_enterprise_id=request.slack_enterprise_id,
            slack_enterprise_name=request.slack_enterprise_name,
            app_id=request.app_id,
            bot_user_id=request.bot_user_id,
            bot_token=request.bot_token,
            user_token=request.user_token,
            bot_scopes=request.bot_scopes,
            user_scopes=request.user_scopes,
            installed_by_slack_user_id=request.installed_by_slack_user_id,
            installed_by_user_id=current_user.auth0_user_id,
            incoming_webhook=request.incoming_webhook,
            response_metadata={"source": "admin_api"},
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _installation_response(installation)


@router.patch("/installations/{slack_team_id}", response_model=SlackInstallationResponse)
async def set_slack_installation_status(
    slack_team_id: str,
    request: SlackInstallationStatusRequest,
    current_user: Auth0User = Depends(_require_slack_admin),
) -> SlackInstallationResponse:
    try:
        installation = await get_slack_integration_service().set_installation_enabled(
            tenant_id=current_user.tenant_name,
            slack_team_id=slack_team_id,
            is_enabled=request.is_enabled,
        )
    except SlackInstallationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _installation_response(installation)


@router.delete("/installations/{slack_team_id}", status_code=204)
async def revoke_slack_installation(
    slack_team_id: str,
    current_user: Auth0User = Depends(_require_slack_admin),
) -> None:
    try:
        await get_slack_integration_service().revoke_installation(
            tenant_id=current_user.tenant_name,
            slack_team_id=slack_team_id,
        )
    except SlackInstallationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/installations/{slack_team_id}", response_model=SlackInstallationResponse)
async def get_slack_installation(
    slack_team_id: str,
    include_disabled: bool = False,
    current_user: Auth0User = Depends(_require_slack_admin),
) -> SlackInstallationResponse:
    installation = await get_slack_integration_service().get_installation(
        tenant_id=current_user.tenant_name,
        slack_team_id=slack_team_id,
        include_disabled=include_disabled,
    )
    if installation is None:
        raise HTTPException(status_code=404, detail=f"Slack workspace {slack_team_id!r} is not installed.")
    if not bool(installation.is_enabled) and not include_disabled:
        raise HTTPException(status_code=404, detail=f"Slack workspace {slack_team_id!r} is not installed.")
    return _installation_response(installation)


@router.get("/user-links", response_model=SlackUserLinkListResponse)
async def list_slack_user_links(
    slack_team_id: str | None = Query(default=None, max_length=64),
    current_user: Auth0User = Depends(_require_slack_admin),
) -> SlackUserLinkListResponse:
    links = await get_slack_integration_service().list_user_links(
        tenant_id=current_user.tenant_name,
        slack_team_id=slack_team_id,
    )
    return SlackUserLinkListResponse(user_links=[_user_link_response(link) for link in links])


@router.post("/user-links", response_model=SlackUserLinkResponse)
async def upsert_slack_user_link(
    request: SlackUserLinkRequest,
    current_user: Auth0User = Depends(_require_slack_admin),
) -> SlackUserLinkResponse:
    link = await get_slack_integration_service().upsert_user_link(
        tenant_id=current_user.tenant_name,
        slack_team_id=request.slack_team_id,
        slack_user_id=request.slack_user_id,
        auth0_user_id=request.auth0_user_id,
        email=request.email,
        display_name=request.display_name,
        linked_by_user_id=current_user.auth0_user_id,
    )
    return _user_link_response(link)
