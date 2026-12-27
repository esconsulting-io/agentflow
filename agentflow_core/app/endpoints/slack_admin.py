"""Tenant-admin Slack integration control plane."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal, TypedDict, cast
import uuid

from fastapi import APIRouter, Depends, File, HTTPException, Path, Query, Request, Response, UploadFile
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr, StrictStr, field_validator

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import TENANT_ADMIN, authorize
from agentflow_core.app.endpoints.principal_guards import require_tenant_admin_principal, require_user_principal
from agentflow_core.app.endpoints.shared import invalidate_agent_runtime_cache
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.config.settings import settings
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.slack_provisioning import SlackBotUsername, SlackProvisioningStatus
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.slack.app_provisioning import (
    MAX_SLACK_ICON_BYTES,
    SlackAppProvisioningService,
    SlackBotAppearance,
    SlackProvisioningConflictError,
    SlackProvisioningError,
    SlackProvisioningNotConfiguredError,
)
from agentflow_core.slack.identity import slack_bot_identity
from agentflow_core.slack.records import SlackBotRecord, SlackInstallationRecord, SlackUserLinkRecord
from agentflow_core.slack.scopes import SLACK_BOT_SCOPE_PATTERN
from agentflow_core.slack.slack_integration_service import (
    DEFAULT_SLACK_BOT_ID,
    SlackAppSettings,
    SlackInstallationDisabledError,
    SlackInstallationNotFoundError,
    SlackIntegrationError,
    SlackIntegrationService,
    SlackOAuthRedirectUriError,
    SlackUserLinkAssignmentConflictError,
    get_slack_integration_service,
    resolve_workspace_slack_bot_id,
)
from agentflow_core.slack.workspace_access import SlackWorkspaceAccessService

logger = get_logger()
router = APIRouter(prefix="/admin/slack", tags=["admin-slack"])

_SLACK_ADMIN_DETAIL = "Tenant admin permission required for Slack integration settings."


async def _require_slack_admin(
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AuthenticatedPrincipal:
    await require_tenant_admin_principal(
        current_user,
        detail=_SLACK_ADMIN_DETAIL,
    )
    return current_user


_SlackAdmin = Annotated[
    AuthenticatedPrincipal,
    authorize(TENANT_ADMIN, detail=_SLACK_ADMIN_DETAIL, principal=Depends(get_current_principal)),
]


def _current_slack_user_principal_id(principal: AuthenticatedPrincipal) -> str:
    """The current human's canonical principal ID, the key Slack user links are stored under."""
    require_user_principal(principal, detail="Slack account linking requires a human user.")
    return principal.user_id


async def _require_link_installation(service: SlackIntegrationService, tenant_id: str, slack_team_id: str) -> None:
    try:
        await service.require_enabled_installation(tenant_id=tenant_id, slack_team_id=slack_team_id)
    except SlackInstallationNotFoundError as exc:
        raise ApiError(
            404, ErrorCode.SLACK_INSTALLATION_NOT_FOUND, "Slack workspace installation not found for this bot."
        ) from exc
    except SlackInstallationDisabledError as exc:
        raise ApiError(409, ErrorCode.SLACK_INSTALLATION_DISABLED, "Slack workspace installation is disabled.") from exc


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
    command_request_url: str | None = None
    bot_scopes: str | None = None
    user_scopes: str | None = None
    default_agent_ref: str
    provisioning: SlackProvisioningStatus | None = None


SlackBotScope = Annotated[str, Field(pattern=SLACK_BOT_SCOPE_PATTERN)]


class SlackBotRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    agent_id: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)
    commands: list[Annotated[str, Field(pattern=r"^/[a-z0-9_-]{1,31}$")]] = Field(default_factory=list)
    bot_scopes: list[SlackBotScope] = Field(min_length=1)
    is_active: bool = True

    @field_validator("commands", "bot_scopes")
    @classmethod
    def _unique_values(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValueError("Values must be unique")
        return values


class SlackBotUpdateRequest(SlackBotRequest):
    """Keep unconfigured bots editable without inventing requested permissions."""

    bot_scopes: list[SlackBotScope]


class SlackBotResponse(SlackBotRequest):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    display_name: str
    bot_scopes: list[str]


# Slack bots are per-agent workspace configuration.
SLACK_BOT_LIST_LIMIT = 100


@router.get("/bots", response_model=list[SlackBotResponse])
async def list_slack_bots(
    current_user: AuthenticatedPrincipal = Depends(_require_slack_admin),
    limit: Annotated[
        int, Query(ge=1, le=SLACK_BOT_LIST_LIMIT, description="Most bots to return, by name")
    ] = SLACK_BOT_LIST_LIMIT,
) -> list[SlackBotResponse]:
    profiles = await SlackAppProvisioningService().list_bot_profiles(tenant_id=current_user.tenant_name, limit=limit)
    return [_bot_response(bot, name) for bot, name in profiles]


@router.post("/bots", response_model=SlackBotResponse, status_code=201)
async def create_slack_bot(
    body: SlackBotRequest,
    current_user: _SlackAdmin,
) -> SlackBotResponse:
    return await _save_bot(uuid.uuid4(), body, current_user)


@router.put("/bots/{bot_id}", response_model=SlackBotResponse)
async def update_slack_bot(
    bot_id: uuid.UUID,
    body: SlackBotUpdateRequest,
    current_user: _SlackAdmin,
) -> SlackBotResponse:
    return await _save_bot(bot_id, body, current_user)


async def _save_bot(bot_id: uuid.UUID, body: SlackBotRequest, user: AuthenticatedPrincipal) -> SlackBotResponse:
    try:
        bot = await get_slack_integration_service(bot_id).save_bot(
            tenant_id=user.tenant_name, updated_by_user_id=user.user_id, **body.model_dump()
        )
    except ValueError as exc:
        raise ApiError(400, ErrorCode.SLACK_BOT_INVALID, str(exc)) from exc
    appearance = await SlackAppProvisioningService().get_bot_appearance(tenant_id=user.tenant_name, bot_id=bot_id)
    return _bot_response(bot, appearance.display_name)


def _bot_response(bot: SlackBotRecord, display_name: str) -> SlackBotResponse:
    row = cast(Any, bot)
    return SlackBotResponse(
        id=row.id,
        agent_id=row.agent_id,
        name=row.name,
        commands=row.commands,
        bot_scopes=row.bot_scopes,
        is_active=row.is_active,
        display_name=display_name,
    )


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


class SlackCurrentUserLinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slack_team_id: str = Field(pattern=r"^T[A-Z0-9]+$", max_length=64)
    slack_user_id: str = Field(pattern=r"^[UW][A-Z0-9]+$", max_length=64)


class SlackUserLinkRequest(SlackCurrentUserLinkRequest):
    principal_id: str = Field(..., min_length=1, max_length=255)
    email: str | None = Field(default=None, max_length=320)
    display_name: str | None = Field(default=None, max_length=255)


class SlackUserLinkResponse(BaseModel):
    id: str
    slack_team_id: str
    slack_user_id: str
    principal_id: str
    email: str | None = None
    display_name: str | None = None
    is_active: bool


class SlackUserLinkListResponse(BaseModel):
    user_links: list[SlackUserLinkResponse]


def _installation_response(installation: SlackInstallationRecord) -> SlackInstallationResponse:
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
        is_enabled=row.archived_at is None,
    )


def _user_link_response(user_link: SlackUserLinkRecord) -> SlackUserLinkResponse:
    row = cast(Any, user_link)
    return SlackUserLinkResponse(
        id=str(row.id),
        slack_team_id=row.slack_team_id,
        slack_user_id=row.slack_user_id,
        principal_id=row.principal_id,
        email=row.email,
        display_name=row.display_name,
        # Wire contract: is_active stays, computed from the lifecycle column.
        is_active=row.archived_at is None,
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
    bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID,
) -> SlackSettingsResponse:
    app_settings = await get_slack_integration_service(bot_id).get_app_settings(tenant_id=current_user.tenant_name)
    return await _settings_response(request, current_user.tenant_name, app_settings, bot_id)


class _SlackAppSettingsUpdates(TypedDict, total=False):
    """The Slack app settings fields a request sent; unsent fields keep their stored value."""

    client_id: str | None
    client_secret: str | None
    signing_secret: str | None
    app_token: str | None


@router.put("/settings", response_model=SlackSettingsResponse)
async def save_slack_settings(
    request_body: SlackAppSettingsRequest,
    request: Request,
    current_user: _SlackAdmin,
    bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID,
) -> SlackSettingsResponse:
    sent = request_body.model_fields_set
    updates: _SlackAppSettingsUpdates = {}
    if "client_id" in sent:
        updates["client_id"] = request_body.client_id
    if "client_secret" in sent:
        updates["client_secret"] = request_body.client_secret
    if "signing_secret" in sent:
        updates["signing_secret"] = request_body.signing_secret
    if "app_token" in sent:
        updates["app_token"] = request_body.app_token
    try:
        app_settings = await get_slack_integration_service(bot_id).save_app_settings(
            tenant_id=current_user.tenant_name,
            updated_by_user_id=current_user.user_id,
            **updates,
        )
    except ValueError as exc:
        raise ApiError(400, ErrorCode.SLACK_SETTINGS_INVALID, str(exc)) from exc
    await invalidate_agent_runtime_cache("Slack app settings update", raise_on_failure=False)
    return await _settings_response(request, current_user.tenant_name, app_settings, bot_id)


async def _settings_response(
    request: Request, tenant_id: str, app_settings: SlackAppSettings, bot_id: uuid.UUID
) -> SlackSettingsResponse:
    if app_settings.agent_id is None and bot_id != DEFAULT_SLACK_BOT_ID:
        raise ApiError(404, ErrorCode.SLACK_BOT_NOT_FOUND, "Slack bot not found.")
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
        provisioning=app_settings.provisioning,
        redirect_uri=settings.SLACK_REDIRECT_URI,
        event_request_url=str(
            request.url_for("receive_tenant_slack_event", tenant_id=tenant_id).include_query_params(bot_id=str(bot_id))
        ),
        interactivity_request_url=str(
            request.url_for("receive_tenant_slack_interactivity", tenant_id=tenant_id).include_query_params(
                bot_id=str(bot_id)
            )
        ),
        bot_scopes=",".join(app_settings.bot_scopes) if app_settings.bot_scopes else settings.SLACK_BOT_SCOPES,
        command_request_url=str(
            request.url_for("receive_tenant_slack_command", tenant_id=tenant_id).include_query_params(
                bot_id=str(bot_id)
            )
        ),
        user_scopes=settings.SLACK_USER_SCOPES,
        default_agent_ref=app_settings.agent_id if app_settings.agent_id is not None else MAIN_AGENT_NAME,
    )


@router.get("/health", response_model=SlackHealthResponse)
async def get_slack_health(
    current_user: AuthenticatedPrincipal = Depends(_require_slack_admin),
    bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID,
) -> SlackHealthResponse:
    service = get_slack_integration_service(bot_id)
    installations = await service.list_installations(
        tenant_id=current_user.tenant_name,
        include_disabled=True,
    )
    enabled_count = sum(1 for installation in installations if installation.archived_at is None)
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
    if app_settings.agent_id is None and bot_id != DEFAULT_SLACK_BOT_ID:
        raise ApiError(404, ErrorCode.SLACK_BOT_NOT_FOUND, "Slack bot not found.")
    status = "ok" if configured and enabled_count > 0 and user_links and app_settings.is_active else "misconfigured"
    return SlackHealthResponse(
        status=status,
        client_id_configured=app_settings.client_id_configured,
        client_secret_configured=app_settings.client_secret_configured,
        signing_secret_configured=app_settings.signing_secret_configured,
        app_token_configured=app_settings.app_token_configured,
        socket_mode_enabled=app_settings.app_token_configured,
        default_agent_ref=app_settings.agent_id if app_settings.agent_id is not None else MAIN_AGENT_NAME,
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
    bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID,
) -> SlackOAuthInstallUrlResponse:
    if current_user.principal_kind == "human":
        _current_slack_user_principal_id(current_user)
    service = get_slack_integration_service(bot_id)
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
        raise ApiError(400, ErrorCode.SLACK_REDIRECT_INVALID, str(exc)) from exc
    except ValueError as exc:
        logger.warning(
            "Slack OAuth install URL unavailable", event="slack_admin.install_url_unconfigured", exc_info=True
        )
        raise ApiError(
            503,
            ErrorCode.SLACK_INSTALL_UNCONFIGURED,
            "Slack installation is not configured for this bot. Ask an administrator to finish the Slack setup.",
        ) from exc
    return SlackOAuthInstallUrlResponse(install_url=install_url, state=resolved_state)


@router.post("/oauth/exchange", response_model=SlackInstallationResponse)
async def exchange_slack_oauth_code(
    request: SlackOAuthExchangeRequest,
    current_user: _SlackAdmin,
    bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID,
) -> SlackInstallationResponse:
    service = get_slack_integration_service(bot_id)
    try:
        await service.consume_oauth_state(
            tenant_id=current_user.tenant_name,
            admin_user_id=current_user.user_id,
            state=request.state,
            redirect_uri=request.redirect_uri,
        )
    except ValueError as exc:
        raise ApiError(400, ErrorCode.SLACK_EXCHANGE_INVALID, str(exc)) from exc

    try:
        installation = await service.exchange_oauth_code(
            tenant_id=current_user.tenant_name,
            code=request.code,
            redirect_uri=request.redirect_uri,
            installed_by_user_id=current_user.user_id,
        )
    except ValueError as exc:
        logger.warning(
            "Slack OAuth exchange is not configured", event="slack_admin.exchange_unconfigured", exc_info=True
        )
        raise ApiError(
            503,
            ErrorCode.SLACK_INSTALL_UNCONFIGURED,
            "Slack installation is not configured for this bot, so the install could not be completed.",
        ) from exc
    except RuntimeError as exc:
        logger.warning("Slack OAuth exchange failed", event="slack_admin.exchange_failed", exc_info=True)
        raise ApiError(
            502,
            ErrorCode.SLACK_INSTALL_FAILED,
            "Slack did not complete the installation. Start the Slack install again.",
        ) from exc
    await invalidate_agent_runtime_cache("Slack OAuth installation", raise_on_failure=False)
    return _installation_response(installation)


@router.get("/installations", response_model=SlackInstallationListResponse)
async def list_slack_installations(
    include_disabled: bool = False,
    current_user: AuthenticatedPrincipal = Depends(_require_slack_admin),
    bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID,
) -> SlackInstallationListResponse:
    installations = await get_slack_integration_service(bot_id).list_installations(
        tenant_id=current_user.tenant_name,
        include_disabled=include_disabled,
    )
    return SlackInstallationListResponse(installations=[_installation_response(row) for row in installations])


@router.put("/installations/{slack_team_id}", response_model=SlackInstallationResponse)
async def save_slack_installation(
    slack_team_id: str,
    request: SaveSlackInstallationRequest,
    current_user: _SlackAdmin,
    bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID,
) -> SlackInstallationResponse:
    try:
        installation = await get_slack_integration_service(bot_id).save_installation(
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
        raise ApiError(400, ErrorCode.SLACK_INSTALLATION_INVALID, str(exc)) from exc
    await invalidate_agent_runtime_cache("Slack installation update", raise_on_failure=False)
    return _installation_response(installation)


@router.patch("/installations/{slack_team_id}", response_model=SlackInstallationResponse)
async def set_slack_installation_status(
    slack_team_id: str,
    request: SlackInstallationStatusRequest,
    current_user: _SlackAdmin,
    bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID,
) -> SlackInstallationResponse:
    try:
        installation = await get_slack_integration_service(bot_id).set_installation_enabled(
            tenant_id=current_user.tenant_name,
            slack_team_id=slack_team_id,
            is_enabled=request.is_enabled,
        )
    except SlackInstallationNotFoundError as exc:
        raise ApiError(404, ErrorCode.SLACK_INSTALLATION_NOT_FOUND, str(exc)) from exc
    await invalidate_agent_runtime_cache("Slack installation status update", raise_on_failure=False)
    return _installation_response(installation)


@router.delete("/installations/{slack_team_id}", status_code=204)
async def revoke_slack_installation(
    slack_team_id: str,
    current_user: _SlackAdmin,
    bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID,
) -> None:
    try:
        await get_slack_integration_service(bot_id).revoke_installation(
            tenant_id=current_user.tenant_name,
            slack_team_id=slack_team_id,
        )
    except SlackInstallationNotFoundError as exc:
        raise ApiError(404, ErrorCode.SLACK_INSTALLATION_NOT_FOUND, str(exc)) from exc
    await invalidate_agent_runtime_cache("Slack installation revoke", raise_on_failure=False)


@router.get("/installations/{slack_team_id}", response_model=SlackInstallationResponse)
async def get_slack_installation(
    slack_team_id: str,
    include_disabled: bool = False,
    current_user: AuthenticatedPrincipal = Depends(_require_slack_admin),
    bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID,
) -> SlackInstallationResponse:
    installation = await get_slack_integration_service(bot_id).get_installation(
        tenant_id=current_user.tenant_name,
        slack_team_id=slack_team_id,
        include_disabled=include_disabled,
    )
    if installation is None:
        raise ApiError(
            404, ErrorCode.SLACK_INSTALLATION_NOT_FOUND, f"Slack workspace {slack_team_id!r} is not installed."
        )
    if installation.archived_at is not None and not include_disabled:
        raise ApiError(
            404, ErrorCode.SLACK_INSTALLATION_NOT_FOUND, f"Slack workspace {slack_team_id!r} is not installed."
        )
    return _installation_response(installation)


@router.post("/installations/{slack_team_id}/test", response_model=SlackInstallationTestResponse)
async def test_slack_installation(
    slack_team_id: str,
    current_user: _SlackAdmin,
    bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID,
) -> SlackInstallationTestResponse:
    try:
        result = await get_slack_integration_service(bot_id).test_installation_connection(
            tenant_id=current_user.tenant_name,
            slack_team_id=slack_team_id,
        )
    except SlackInstallationNotFoundError as exc:
        raise ApiError(404, ErrorCode.SLACK_INSTALLATION_NOT_FOUND, str(exc)) from exc
    except SlackInstallationDisabledError as exc:
        raise ApiError(400, ErrorCode.SLACK_INSTALLATION_DISABLED, str(exc)) from exc
    except SlackIntegrationError as exc:
        logger.warning(
            "Slack installation connection test failed", event="slack_admin.connection_test_failed", exc_info=True
        )
        raise ApiError(
            502,
            ErrorCode.SLACK_TEST_FAILED,
            "Slack did not accept the installation's connection test. Try again shortly.",
        ) from exc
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
    bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID,
) -> SlackUserLinkListResponse:
    links = await get_slack_integration_service(bot_id).list_user_links(
        tenant_id=current_user.tenant_name,
        slack_team_id=slack_team_id,
    )
    return SlackUserLinkListResponse(user_links=[_user_link_response(link) for link in links])


@router.post("/user-links", response_model=SlackUserLinkResponse)
async def upsert_slack_user_link(
    request: SlackUserLinkRequest,
    current_user: _SlackAdmin,
    bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID,
) -> SlackUserLinkResponse:
    service = get_slack_integration_service(bot_id)
    await _require_link_installation(service, current_user.tenant_name, request.slack_team_id)
    try:
        link = await service.upsert_user_link(
            tenant_id=current_user.tenant_name,
            slack_team_id=request.slack_team_id,
            slack_user_id=request.slack_user_id,
            principal_id=request.principal_id,
            email=request.email,
            display_name=request.display_name,
            linked_by_user_id=current_user.user_id,
        )
    except SlackUserLinkAssignmentConflictError as exc:
        raise ApiError(409, ErrorCode.SLACK_LINK_CONFLICT, str(exc)) from exc
    except ValueError as exc:
        raise ApiError(400, ErrorCode.SLACK_LINK_INVALID, str(exc)) from exc
    return _user_link_response(link)


@router.post("/user-links/me", response_model=SlackUserLinkResponse)
async def link_current_slack_user(
    request: SlackCurrentUserLinkRequest,
    current_user: _SlackAdmin,
) -> SlackUserLinkResponse:
    """Link the caller in a workspace through the bot installed there; user links are workspace-scoped."""
    principal_id = _current_slack_user_principal_id(current_user)
    try:
        bot_id = await resolve_workspace_slack_bot_id(
            tenant_id=current_user.tenant_name, slack_team_id=request.slack_team_id
        )
    except SlackInstallationNotFoundError as exc:
        raise ApiError(404, ErrorCode.SLACK_INSTALLATION_NOT_FOUND, str(exc)) from exc
    try:
        link = await get_slack_integration_service(bot_id).upsert_user_link(
            tenant_id=current_user.tenant_name,
            slack_team_id=request.slack_team_id,
            slack_user_id=request.slack_user_id,
            principal_id=principal_id,
            email=current_user.email,
            display_name=current_user.name,
            linked_by_user_id=principal_id,
        )
    except SlackUserLinkAssignmentConflictError as exc:
        raise ApiError(409, ErrorCode.SLACK_LINK_CONFLICT, str(exc)) from exc
    return _user_link_response(link)


@router.delete("/user-links/{link_id}", status_code=204, response_class=Response)
async def unlink_slack_user(
    link_id: uuid.UUID,
    current_user: _SlackAdmin,
    bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID,
) -> Response:
    changed = await get_slack_integration_service(bot_id).deactivate_user_link(
        tenant_id=current_user.tenant_name, link_id=link_id, updated_by_user_id=current_user.user_id
    )
    if not changed:
        raise ApiError(404, ErrorCode.SLACK_LINK_NOT_FOUND, "Slack user link not found for this bot.")
    return Response(status_code=204)


class SlackProvisionerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refresh_token: SecretStr = Field(min_length=1, max_length=4096)


class SlackProvisionerResponse(BaseModel):
    configured: bool
    slack_team_id: str | None
    expires_at: AwareDatetime | None


class SlackBotProvisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_username: SlackBotUsername
    redirect_uri: str = Field(min_length=1, max_length=2048)


class SlackBotProvisionResponse(BaseModel):
    app_id: str = Field(pattern=r"^A[A-Z0-9]+$")
    status: Literal["ready"] = "ready"


def _provisioning_http_error(exc: ValueError | SlackProvisioningError) -> HTTPException:
    if isinstance(exc, (SlackProvisioningNotConfiguredError, SlackProvisioningConflictError)):
        status_code = 409
    else:
        status_code = 400 if isinstance(exc, ValueError) else 502
    return ApiError(status_code, ErrorCode.SLACK_PROVISIONING_FAILED, redact_text(str(exc)))


class SlackBotAppearanceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    display_name: str = Field(min_length=1, max_length=80)


@router.get("/bots/{bot_id}/appearance", response_model=SlackBotAppearance)
async def get_slack_bot_appearance(
    bot_id: uuid.UUID,
    current_user: Annotated[AuthenticatedPrincipal, Depends(_require_slack_admin)],
) -> SlackBotAppearance:
    try:
        return await SlackAppProvisioningService().get_bot_appearance(tenant_id=current_user.tenant_name, bot_id=bot_id)
    except ValueError as exc:
        raise ApiError(404, ErrorCode.SLACK_BOT_NOT_FOUND, str(exc)) from exc


@router.put("/bots/{bot_id}/appearance", response_model=SlackBotAppearance)
async def set_slack_bot_appearance(
    bot_id: uuid.UUID,
    request: SlackBotAppearanceRequest,
    current_user: _SlackAdmin,
) -> SlackBotAppearance:
    try:
        return await SlackAppProvisioningService().set_bot_display_name(
            tenant_id=current_user.tenant_name,
            bot_id=bot_id,
            user_id=current_user.user_id,
            display_name=request.display_name,
        )
    except (ValueError, SlackProvisioningError) as exc:
        raise _provisioning_http_error(exc) from exc


@router.put("/bots/{bot_id}/icon", response_model=SlackBotAppearance)
async def set_slack_bot_icon(
    bot_id: uuid.UUID,
    current_user: _SlackAdmin,
    image: Annotated[UploadFile, File()],
) -> SlackBotAppearance:
    content = await image.read(MAX_SLACK_ICON_BYTES + 1)
    if len(content) > MAX_SLACK_ICON_BYTES:
        raise ApiError(413, ErrorCode.REQUEST_TOO_LARGE, "Choose an image no larger than 5 MB.")
    try:
        return await SlackAppProvisioningService().set_bot_icon(
            tenant_id=current_user.tenant_name, bot_id=bot_id, user_id=current_user.user_id, content=content
        )
    except (ValueError, SlackProvisioningError) as exc:
        raise _provisioning_http_error(exc) from exc


@router.get("/provisioning", response_model=SlackProvisionerResponse)
async def get_slack_provisioner(
    current_user: Annotated[AuthenticatedPrincipal, Depends(_require_slack_admin)],
) -> SlackProvisionerResponse:
    try:
        result = await SlackAppProvisioningService().get_authorization_status(tenant_id=current_user.tenant_name)
    except (ValueError, SlackProvisioningError) as exc:
        raise _provisioning_http_error(exc) from exc
    return SlackProvisionerResponse(
        configured=result.configured, slack_team_id=result.slack_team_id, expires_at=result.expires_at
    )


@router.put("/provisioning", response_model=SlackProvisionerResponse)
async def configure_slack_provisioner(
    body: SlackProvisionerRequest,
    current_user: _SlackAdmin,
) -> SlackProvisionerResponse:
    try:
        result = await SlackAppProvisioningService().configure_authorization(
            tenant_id=current_user.tenant_name,
            refresh_token=body.refresh_token.get_secret_value(),
            user_id=current_user.user_id,
        )
    except (ValueError, SlackProvisioningError) as exc:
        raise _provisioning_http_error(exc) from exc
    return SlackProvisionerResponse(
        configured=result.configured, slack_team_id=result.slack_team_id, expires_at=result.expires_at
    )


@router.post("/bots/{bot_id}/provision", response_model=SlackBotProvisionResponse)
async def provision_slack_bot(
    bot_id: uuid.UUID,
    body: SlackBotProvisionRequest,
    request: Request,
    current_user: _SlackAdmin,
) -> SlackBotProvisionResponse:
    try:
        result = await SlackAppProvisioningService().provision_bot(
            tenant_id=current_user.tenant_name,
            bot_id=bot_id,
            user_id=current_user.user_id,
            redirect_uri=body.redirect_uri,
            bot_username=body.bot_username,
            event_request_url=str(
                request.url_for("receive_tenant_slack_event", tenant_id=current_user.tenant_name).include_query_params(
                    bot_id=str(bot_id)
                )
            ),
            command_request_url=str(
                request.url_for(
                    "receive_tenant_slack_command", tenant_id=current_user.tenant_name
                ).include_query_params(bot_id=str(bot_id))
            ),
            interactivity_request_url=str(
                request.url_for(
                    "receive_tenant_slack_interactivity", tenant_id=current_user.tenant_name
                ).include_query_params(bot_id=str(bot_id))
            ),
        )
    except (ValueError, SlackProvisioningError) as exc:
        raise _provisioning_http_error(exc) from exc
    return SlackBotProvisionResponse(app_id=result.app_id)


class SlackWorkspaceAccessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool


class SlackWorkspaceAccessResponse(SlackWorkspaceAccessRequest):
    slack_team_id: str
    bot_principal_id: str
    missing_scopes: list[str]


@router.get("/workspaces/{slack_team_id}/access", response_model=SlackWorkspaceAccessResponse)
async def get_workspace_access(
    slack_team_id: Annotated[str, Path(pattern=r"^T[A-Z0-9]{1,63}$")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(_require_slack_admin)],
    bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID,
) -> SlackWorkspaceAccessResponse:
    service = get_slack_integration_service(bot_id)
    await _require_link_installation(service, current_user.tenant_name, slack_team_id)
    installation = await service.get_installation(tenant_id=current_user.tenant_name, slack_team_id=slack_team_id)
    if installation is None:
        raise ApiError(404, ErrorCode.SLACK_INSTALLATION_NOT_FOUND, "Slack installation not found.")
    return SlackWorkspaceAccessResponse(
        enabled=await SlackWorkspaceAccessService().enabled(tenant_id=current_user.tenant_name, team_id=slack_team_id),
        slack_team_id=slack_team_id,
        bot_principal_id=slack_bot_identity(current_user.tenant_name, bot_id).user_id,
        missing_scopes=sorted({"users:read", "users:read.email"} - set(installation.bot_scopes)),
    )


@router.put("/workspaces/{slack_team_id}/access", response_model=SlackWorkspaceAccessResponse)
async def set_workspace_access(
    slack_team_id: Annotated[str, Path(pattern=r"^T[A-Z0-9]{1,63}$")],
    body: SlackWorkspaceAccessRequest,
    current_user: _SlackAdmin,
    bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID,
) -> SlackWorkspaceAccessResponse:
    access = await get_workspace_access(slack_team_id, current_user, bot_id)
    if body.enabled and access.missing_scopes:
        raise ApiError(
            409,
            ErrorCode.SLACK_RECONNECT_REQUIRED,
            "Reconnect this Slack bot to verify workspace members and enable workspace access.",
        )
    await SlackWorkspaceAccessService().set_enabled(
        tenant_id=current_user.tenant_name,
        team_id=slack_team_id,
        enabled=body.enabled,
        updated_by=current_user.user_id,
    )
    return access.model_copy(update={"enabled": body.enabled})
