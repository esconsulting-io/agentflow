"""Tenant-admin Slack integration control plane."""

from __future__ import annotations

from datetime import datetime
from typing import Any, cast

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.shared import invalidate_agent_runtime_cache
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from config.settings import MAIN_AGENT_NAME, settings
from framework.database.migration_models import SlackInstallation, SlackUserLink
from framework.services.slack_integration_service import (
    SlackAppSettings,
    SlackInstallationDisabledError,
    SlackInstallationNotFoundError,
    SlackIntegrationError,
    SlackOAuthRedirectUriError,
    get_slack_integration_service,
)

router = APIRouter(prefix="/admin/slack", tags=["admin-slack"])


async def _require_slack_admin(
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AuthenticatedPrincipal:
    await require_tenant_admin_principal(
        current_user,
        detail="Tenant admin permission required for Slack integration settings.",
    )
    return current_user


class SlackSettingsResponse(BaseModel):
    client_id: str | None = None
    client_id_configured: bool
    client_secret_configured: bool
    signing_secret_configured: bool
    app_token_configured: bool
    client_secret_last_four: str | None = None
    signing_secret_last_four: str | None = None
    app_token_last_four: str | None = None
    socket_mode_enabled: bool
    redirect_uri: str | None = None
    event_request_url: str | None = None
    interactivity_request_url: str | None = None
    bot_scopes: str | None = None
    user_scopes: str | None = None
    default_agent_ref: str


class SlackAppSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: str | None = Field(default=None, max_length=255)
    client_secret: str | None = Field(default=None, max_length=4096)
    signing_secret: str | None = Field(default=None, max_length=4096)
    app_token: str | None = Field(default=None, max_length=4096)

    @field_validator("client_id", "client_secret", "signing_secret", "app_token")
    @classmethod
    def _validate_optional_non_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            raise ValueError("Value cannot be blank.")
        return value.strip()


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
    bot_scopes: list[StrictStr] | None = None
    user_scopes: list[StrictStr] | None = None
    incoming_webhook: dict[str, Any] | None = None

    @field_validator("bot_scopes", "user_scopes")
    @classmethod
    def _validate_scope_list(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return value
        cleaned: list[str] = []
        for scope in value:
            stripped = scope.strip()
            if not stripped:
                raise ValueError("Slack scopes cannot be blank.")
            cleaned.append(stripped)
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


class SlackInstallationTestResponse(BaseModel):
    slack_team_id: str
    ok: bool
    tested_at: datetime
    team: str | None = None
    team_id: str | None = None
    user_id: str | None = None
    bot_id: str | None = None
    error: str | None = None


class SlackHealthResponse(BaseModel):
    status: str
    client_id_configured: bool
    client_secret_configured: bool
    signing_secret_configured: bool
    app_token_configured: bool
    socket_mode_enabled: bool
    default_agent_ref: str
    installations_total: int
    installations_enabled: int
    last_installation_at: datetime | None = None
    last_event_at: datetime | None = None
    last_event_status: str | None = None
    last_event_error: str | None = None
    last_tested_at: datetime | None = None
    last_test_error: str | None = None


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
    row = cast(Any, installation)
    return SlackInstallationResponse(
        id=str(row.id),
        slack_team_id=row.slack_team_id,
        slack_team_name=row.slack_team_name,
        slack_enterprise_id=row.slack_enterprise_id,
        slack_enterprise_name=row.slack_enterprise_name,
        app_id=row.app_id,
        bot_user_id=row.bot_user_id,
        installed_by_slack_user_id=row.installed_by_slack_user_id,
        installed_by_user_id=row.installed_by_user_id,
        bot_scopes=list(row.bot_scopes or []),
        user_scopes=list(row.user_scopes or []),
        bot_token_fingerprint=row.bot_token_fingerprint,
        bot_token_last_four=row.bot_token_last_four,
        user_token_fingerprint=row.user_token_fingerprint,
        user_token_last_four=row.user_token_last_four,
        has_bot_token=bool(row.encrypted_bot_token),
        has_user_token=bool(row.encrypted_user_token),
        is_enabled=bool(row.is_enabled),
    )


def _user_link_response(user_link: SlackUserLink) -> SlackUserLinkResponse:
    row = cast(Any, user_link)
    return SlackUserLinkResponse(
        id=str(row.id),
        slack_team_id=row.slack_team_id,
        slack_user_id=row.slack_user_id,
        auth0_user_id=row.auth0_user_id,
        email=row.email,
        display_name=row.display_name,
        is_active=bool(row.is_active),
    )


def _event_error_message(error_info: Any) -> str | None:
    if not error_info:
        return None
    if isinstance(error_info, dict):
        for key in ("message", "error", "detail"):
            value = error_info.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return str(error_info)
    return str(error_info)


@router.get("/settings", response_model=SlackSettingsResponse)
async def get_slack_settings(
    request: Request,
    current_user: AuthenticatedPrincipal = Depends(_require_slack_admin),
) -> SlackSettingsResponse:
    app_settings = await get_slack_integration_service().get_app_settings(tenant_id=current_user.tenant_name)
    return _settings_response(request, current_user.tenant_name, app_settings)


@router.put("/settings", response_model=SlackSettingsResponse)
async def save_slack_settings(
    request_body: SlackAppSettingsRequest,
    request: Request,
    current_user: AuthenticatedPrincipal = Depends(_require_slack_admin),
) -> SlackSettingsResponse:
    updates: dict[str, str | None] = {}
    for field_name in ("client_id", "client_secret", "signing_secret", "app_token"):
        if field_name in request_body.model_fields_set:
            updates[field_name] = getattr(request_body, field_name)
    try:
        app_settings = await get_slack_integration_service().save_app_settings(
            tenant_id=current_user.tenant_name,
            updated_by_user_id=current_user.user_id,
            **updates,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await invalidate_agent_runtime_cache("Slack app settings update", raise_on_failure=False)
    return _settings_response(request, current_user.tenant_name, app_settings)


def _settings_response(request: Request, tenant_id: str, app_settings: SlackAppSettings) -> SlackSettingsResponse:
    return SlackSettingsResponse(
        client_id=app_settings.client_id,
        client_id_configured=app_settings.client_id_configured,
        client_secret_configured=app_settings.client_secret_configured,
        signing_secret_configured=app_settings.signing_secret_configured,
        app_token_configured=app_settings.app_token_configured,
        client_secret_last_four=app_settings.client_secret_last_four,
        signing_secret_last_four=app_settings.signing_secret_last_four,
        app_token_last_four=app_settings.app_token_last_four,
        socket_mode_enabled=app_settings.app_token_configured,
        redirect_uri=settings.SLACK_REDIRECT_URI,
        event_request_url=str(request.url_for("receive_tenant_slack_event", tenant_id=tenant_id)),
        interactivity_request_url=str(request.url_for("receive_tenant_slack_interactivity", tenant_id=tenant_id)),
        bot_scopes=settings.SLACK_BOT_SCOPES,
        user_scopes=settings.SLACK_USER_SCOPES,
        default_agent_ref=MAIN_AGENT_NAME,
    )


@router.get("/health", response_model=SlackHealthResponse)
async def get_slack_health(
    current_user: AuthenticatedPrincipal = Depends(_require_slack_admin),
) -> SlackHealthResponse:
    service = get_slack_integration_service()
    installations = await service.list_installations(
        tenant_id=current_user.tenant_name,
        include_disabled=True,
    )
    enabled_count = sum(1 for installation in installations if bool(installation.is_enabled))
    app_settings = await service.get_app_settings(tenant_id=current_user.tenant_name)
    latest_event = await service.get_latest_event_receipt(tenant_id=current_user.tenant_name)
    user_links = await service.list_user_links(tenant_id=current_user.tenant_name)
    last_installation = installations[0] if installations else None
    latest_event_row = cast(Any, latest_event) if latest_event is not None else None
    last_installation_row = cast(Any, last_installation) if last_installation is not None else None
    latest_event_status = latest_event_row.processing_status if latest_event_row is not None else None
    configured = (
        app_settings.client_id_configured
        and app_settings.client_secret_configured
        and app_settings.signing_secret_configured
    )
    status = "ok" if configured and enabled_count > 0 and len(user_links) > 0 else "misconfigured"
    return SlackHealthResponse(
        status=status,
        client_id_configured=app_settings.client_id_configured,
        client_secret_configured=app_settings.client_secret_configured,
        signing_secret_configured=app_settings.signing_secret_configured,
        app_token_configured=app_settings.app_token_configured,
        socket_mode_enabled=app_settings.app_token_configured,
        default_agent_ref=MAIN_AGENT_NAME,
        installations_total=len(installations),
        installations_enabled=enabled_count,
        last_installation_at=last_installation_row.updated_at if last_installation_row is not None else None,
        last_event_at=latest_event_row.received_at if latest_event_row is not None else None,
        last_event_status=latest_event_status,
        last_event_error=(
            _event_error_message(latest_event_row.error_info)
            if latest_event_row is not None and latest_event_status == "failed"
            else None
        ),
        last_tested_at=app_settings.last_tested_at,
        last_test_error=app_settings.last_test_error,
    )


@router.get("/oauth/install-url", response_model=SlackOAuthInstallUrlResponse)
async def get_slack_oauth_install_url(
    redirect_uri: str | None = Query(default=None, max_length=2048),
    current_user: AuthenticatedPrincipal = Depends(_require_slack_admin),
) -> SlackOAuthInstallUrlResponse:
    service = get_slack_integration_service()
    try:
        resolved_state = await service.create_oauth_state(
            tenant_id=current_user.tenant_name,
            admin_user_id=current_user.user_id,
            redirect_uri=redirect_uri,
        )
        install_url = await service.build_oauth_authorize_url(
            tenant_id=current_user.tenant_name,
            state=resolved_state,
            redirect_uri=redirect_uri,
        )
    except SlackOAuthRedirectUriError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return SlackOAuthInstallUrlResponse(install_url=install_url, state=resolved_state)


@router.post("/oauth/exchange", response_model=SlackInstallationResponse)
async def exchange_slack_oauth_code(
    request: SlackOAuthExchangeRequest,
    current_user: AuthenticatedPrincipal = Depends(_require_slack_admin),
) -> SlackInstallationResponse:
    service = get_slack_integration_service()
    try:
        await service.consume_oauth_state(
            tenant_id=current_user.tenant_name,
            admin_user_id=current_user.user_id,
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
            installed_by_user_id=current_user.user_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    installation_row = cast(Any, installation)
    if installation_row.installed_by_slack_user_id:
        await service.link_installing_admin(
            tenant_id=current_user.tenant_name,
            slack_team_id=installation_row.slack_team_id,
            slack_user_id=installation_row.installed_by_slack_user_id,
            user_id=current_user.user_id,
            auth0_email=current_user.email,
            display_name=current_user.name,
        )
    await invalidate_agent_runtime_cache("Slack OAuth installation", raise_on_failure=False)
    return _installation_response(installation)


@router.get("/installations", response_model=SlackInstallationListResponse)
async def list_slack_installations(
    include_disabled: bool = False,
    current_user: AuthenticatedPrincipal = Depends(_require_slack_admin),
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
    current_user: AuthenticatedPrincipal = Depends(_require_slack_admin),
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
            installed_by_user_id=current_user.user_id,
            incoming_webhook=request.incoming_webhook,
            response_metadata={"source": "admin_api"},
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await invalidate_agent_runtime_cache("Slack installation update", raise_on_failure=False)
    return _installation_response(installation)


@router.patch("/installations/{slack_team_id}", response_model=SlackInstallationResponse)
async def set_slack_installation_status(
    slack_team_id: str,
    request: SlackInstallationStatusRequest,
    current_user: AuthenticatedPrincipal = Depends(_require_slack_admin),
) -> SlackInstallationResponse:
    try:
        installation = await get_slack_integration_service().set_installation_enabled(
            tenant_id=current_user.tenant_name,
            slack_team_id=slack_team_id,
            is_enabled=request.is_enabled,
        )
    except SlackInstallationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await invalidate_agent_runtime_cache("Slack installation status update", raise_on_failure=False)
    return _installation_response(installation)


@router.delete("/installations/{slack_team_id}", status_code=204)
async def revoke_slack_installation(
    slack_team_id: str,
    current_user: AuthenticatedPrincipal = Depends(_require_slack_admin),
) -> None:
    try:
        await get_slack_integration_service().revoke_installation(
            tenant_id=current_user.tenant_name,
            slack_team_id=slack_team_id,
        )
    except SlackInstallationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await invalidate_agent_runtime_cache("Slack installation revoke", raise_on_failure=False)


@router.get("/installations/{slack_team_id}", response_model=SlackInstallationResponse)
async def get_slack_installation(
    slack_team_id: str,
    include_disabled: bool = False,
    current_user: AuthenticatedPrincipal = Depends(_require_slack_admin),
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


@router.post("/installations/{slack_team_id}/test", response_model=SlackInstallationTestResponse)
async def test_slack_installation(
    slack_team_id: str,
    current_user: AuthenticatedPrincipal = Depends(_require_slack_admin),
) -> SlackInstallationTestResponse:
    try:
        result = await get_slack_integration_service().test_installation_connection(
            tenant_id=current_user.tenant_name,
            slack_team_id=slack_team_id,
        )
    except SlackInstallationNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SlackInstallationDisabledError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SlackIntegrationError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return SlackInstallationTestResponse(
        slack_team_id=result.slack_team_id,
        ok=result.ok,
        tested_at=result.tested_at,
        team=result.team,
        team_id=result.team_id,
        user_id=result.user_id,
        bot_id=result.bot_id,
        error=result.error,
    )


@router.get("/user-links", response_model=SlackUserLinkListResponse)
async def list_slack_user_links(
    slack_team_id: str | None = Query(default=None, max_length=64),
    current_user: AuthenticatedPrincipal = Depends(_require_slack_admin),
) -> SlackUserLinkListResponse:
    links = await get_slack_integration_service().list_user_links(
        tenant_id=current_user.tenant_name,
        slack_team_id=slack_team_id,
    )
    return SlackUserLinkListResponse(user_links=[_user_link_response(link) for link in links])


@router.post("/user-links", response_model=SlackUserLinkResponse)
async def upsert_slack_user_link(
    request: SlackUserLinkRequest,
    current_user: AuthenticatedPrincipal = Depends(_require_slack_admin),
) -> SlackUserLinkResponse:
    link = await get_slack_integration_service().upsert_user_link(
        tenant_id=current_user.tenant_name,
        slack_team_id=request.slack_team_id,
        slack_user_id=request.slack_user_id,
        auth0_user_id=request.auth0_user_id,
        email=request.email,
        display_name=request.display_name,
        linked_by_user_id=current_user.user_id,
    )
    return _user_link_response(link)
