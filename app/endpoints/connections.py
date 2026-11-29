"""The signed-in member's connected provider accounts (``/connections``).

``oauth_callback_router`` serves the provider redirect target, ``GET /connections/oauth/callback``. It is
unauthenticated and never accepts a grant: it hands the code to the app page that started the flow, and
``POST /connections/oauth-flows/{flow_id}/complete`` accepts it only for the member who started the flow.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field

from app.api_errors import ApiError, api_error_responses
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from config.settings import local_development_features_enabled, settings
from framework.connections.oauth_broker import (
    ConnectionFlowError,
    ConnectionFlowForbiddenError,
    ConnectionOAuthNotConfiguredError,
    complete_connection_flow,
    discard_connection_flow,
    disconnect_user_connection,
    peek_connection_flow,
    start_connection_flow,
    tenant_from_connection_state,
)
from framework.connections.store import MAX_CONNECTIONS_PAGE, ConnectionRecord, list_user_connections
from framework.database.connection import get_database, tenant_context
from framework.integrations.manifests import get_connection_provider
from framework.logging.enhanced_logger import get_logger
from framework.oauth.handoff import oauth_callback_failure_page, oauth_handoff_page
from framework.oauth.protocol import OAuthOriginError, validate_url_in_origin_allowlist
from framework.security.redaction import redact_text

logger = get_logger()

router = APIRouter(tags=["connections"])
oauth_callback_router = APIRouter(tags=["connections-oauth"])

CONNECTION_OAUTH_HANDOFF_MESSAGE_TYPE = "agentflow:connection-oauth-callback"

CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_user)]


class ConnectionSummary(BaseModel):
    id: str
    provider_id: str
    provider_display_name: str
    label: str = Field(description="The connected account as the provider names it, for example an email address.")
    external_account_id: str
    is_default: bool = Field(description="Whether tools use this account for its provider.")
    status: Literal["active", "needs_reauth", "revoked", "disabled"]
    granted_capabilities: list[str]
    granted_scopes: list[str]
    offline: bool = Field(description="Whether the connection holds a refresh token.")
    token_expires_at: datetime | None
    created_at: datetime


class ConnectionOauthFlowStart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: str = Field(min_length=1)
    capabilities: list[str] = Field(min_length=1, description="Manifest capabilities to grant.")
    completion_url: str = Field(
        description=(
            "App page that receives the authorization code from AgentFlow's callback and completes the flow as the "
            "signed-in member. Its origin must be listed in CONNECTIONS_OAUTH_COMPLETION_ORIGINS."
        )
    )


class ConnectionOauthFlow(BaseModel):
    authorization_url: str
    flow_id: str
    expires_at: datetime


class ConnectionOauthFlowCompletion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, description="Authorization code the provider returned to the callback.")


class ConnectionDisconnect(BaseModel):
    connection_id: str
    revocation: Literal["revoked", "not_supported", "failed"] = Field(
        description="Whether the provider revoked the grant; the stored token is deleted in every case."
    )


def _summary(record: ConnectionRecord) -> ConnectionSummary:
    return ConnectionSummary(
        id=record.id,
        provider_id=record.provider_id,
        provider_display_name=get_connection_provider(record.provider_id).display_name,
        label=record.label,
        external_account_id=record.external_account_id,
        is_default=record.is_default,
        status=record.status,
        granted_capabilities=list(record.granted_capabilities),
        granted_scopes=list(record.granted_scopes),
        offline=record.offline,
        token_expires_at=record.token_expires_at,
        created_at=record.created_at,
    )


def _require_member(current_user: AuthenticatedPrincipal) -> str:
    if current_user.principal_kind != "human" or current_user.identity.provider in {"slack", "teams"}:
        raise ApiError(
            status.HTTP_403_FORBIDDEN,
            "permission_denied",
            "Connections belong to a signed-in member's own account.",
        )
    return current_user.user_id


def _not_configured(message: str) -> ApiError:
    return ApiError(status.HTTP_503_SERVICE_UNAVAILABLE, "connection_oauth_not_configured", redact_text(message))


def _callback_url() -> str:
    callback_url = settings.CONNECTIONS_OAUTH_PUBLIC_CALLBACK_URL
    if not callback_url:
        raise _not_configured("CONNECTIONS_OAUTH_PUBLIC_CALLBACK_URL is not configured")
    parsed = urlsplit(callback_url)
    if parsed.scheme != "https" and not (parsed.scheme == "http" and local_development_features_enabled()):
        raise _not_configured("CONNECTIONS_OAUTH_PUBLIC_CALLBACK_URL must use https (http only in local development)")
    if parsed.query or parsed.fragment or not parsed.hostname:
        raise _not_configured("CONNECTIONS_OAUTH_PUBLIC_CALLBACK_URL must be an absolute URL without query or fragment")
    return callback_url


def _completion_url(completion_url: str) -> str:
    if not settings.CONNECTIONS_OAUTH_COMPLETION_ORIGINS.strip():
        raise _not_configured("CONNECTIONS_OAUTH_COMPLETION_ORIGINS is not configured")
    try:
        validated = validate_url_in_origin_allowlist(
            completion_url,
            allowed_origins_raw=settings.CONNECTIONS_OAUTH_COMPLETION_ORIGINS,
            setting_name="CONNECTIONS_OAUTH_COMPLETION_ORIGINS",
        )
    except OAuthOriginError as exc:
        raise ApiError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "connection_completion_url_invalid", redact_text(str(exc))
        ) from exc
    if urlsplit(validated).scheme != "https" and not local_development_features_enabled():
        raise ApiError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "connection_completion_url_invalid", "completion_url must use https"
        )
    return validated


@router.get(
    "/connections",
    response_model=list[ConnectionSummary],
    summary="List the signed-in member's connected accounts",
    responses=api_error_responses(403),
)
async def list_connections(
    current_user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=MAX_CONNECTIONS_PAGE)] = 100,
) -> list[ConnectionSummary]:
    owner_user_id = _require_member(current_user)
    async with (await get_database()).async_session_factory() as session:
        records = await list_user_connections(session, owner_user_id=owner_user_id, limit=limit)
    return [_summary(record) for record in records]


@router.post(
    "/connections/oauth-flows",
    response_model=ConnectionOauthFlow,
    status_code=status.HTTP_201_CREATED,
    summary="Start connecting one of the signed-in member's provider accounts",
    responses=api_error_responses(403, 422, 503),
)
async def start_connection_oauth_flow(body: ConnectionOauthFlowStart, current_user: CurrentUser) -> ConnectionOauthFlow:
    owner_user_id = _require_member(current_user)
    redirect_uri = _callback_url()
    completion_url = _completion_url(body.completion_url)
    try:
        async with (await get_database()).async_session_factory() as session:
            started = await start_connection_flow(
                session,
                provider_id=body.provider_id,
                capabilities=tuple(body.capabilities),
                user_id=owner_user_id,
                redirect_uri=redirect_uri,
                completion_url=completion_url,
            )
    except ConnectionOAuthNotConfiguredError as exc:
        raise _not_configured(str(exc)) from exc
    except ConnectionFlowError as exc:
        raise ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, "connection_oauth_failed", str(exc)) from exc
    return ConnectionOauthFlow(
        authorization_url=started.authorization_url, flow_id=started.flow_id, expires_at=started.expires_at
    )


@oauth_callback_router.get(
    "/connections/oauth/callback",
    response_class=HTMLResponse,
    name="connection_oauth_callback",
    summary="OAuth provider callback for account connections",
)
async def connection_oauth_callback(
    state: str = Query(...),
    code: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> HTMLResponse:
    """The provider redirect target, configured as ``CONNECTIONS_OAUTH_PUBLIC_CALLBACK_URL``.

    Hands ``code`` and the flow id to the flow's completion URL; the app completes the flow as the signed-in
    member. A provider error or a missing code consumes the flow.
    """
    tenant = tenant_from_connection_state(state)
    if tenant is None:
        return oauth_callback_failure_page()
    async with tenant_context(tenant):
        # The tenant comes only from the verified state, so the database is resolved inside its context.
        database = await get_database()
        async with database.async_session_factory() as session:
            handoff = await peek_connection_flow(session, state=state)
            if handoff is None:
                return oauth_callback_failure_page()
            if error is not None or not code:
                await discard_connection_flow(session, state=state)
                return oauth_callback_failure_page()
    return oauth_handoff_page(
        completion_url=handoff.completion_url,
        message_type=CONNECTION_OAUTH_HANDOFF_MESSAGE_TYPE,
        fields={"provider_id": handoff.provider_id, "flow_id": state, "code": code},
    )


@router.post(
    "/connections/oauth-flows/{flow_id}/complete",
    response_model=ConnectionSummary,
    summary="Complete the signed-in member's connection with the provider's authorization code",
    responses=api_error_responses(403, 422, 503),
)
async def complete_connection_oauth_flow(
    flow_id: Annotated[str, Path(description="The flow id returned when the flow started")],
    body: ConnectionOauthFlowCompletion,
    current_user: CurrentUser,
) -> ConnectionSummary:
    owner_user_id = _require_member(current_user)
    try:
        async with (await get_database()).async_session_factory() as session:
            record = await complete_connection_flow(session, state=flow_id, code=body.code, user_id=owner_user_id)
    except ConnectionFlowForbiddenError as exc:
        raise ApiError(status.HTTP_403_FORBIDDEN, "connection_oauth_forbidden", str(exc)) from exc
    except ConnectionOAuthNotConfiguredError as exc:
        raise _not_configured(str(exc)) from exc
    except ConnectionFlowError as exc:
        logger.warning(
            "Connection OAuth completion failed",
            event="connections.oauth.completion_failed",
            data={"reason": redact_text(str(exc))},
        )
        raise ApiError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "connection_oauth_failed",
            "The connection could not be completed. Start connecting again.",
        ) from exc
    return _summary(record)


@router.delete(
    "/connections/{connection_id}",
    response_model=ConnectionDisconnect,
    summary="Disconnect one of the signed-in member's accounts and revoke its grant at the provider",
    responses=api_error_responses(403, 404, 503),
)
async def delete_connection(
    connection_id: Annotated[UUID, Path(description="The connection to disconnect")],
    current_user: CurrentUser,
) -> ConnectionDisconnect:
    owner_user_id = _require_member(current_user)
    try:
        async with (await get_database()).async_session_factory() as session:
            result = await disconnect_user_connection(
                session, owner_user_id=owner_user_id, connection_id=str(connection_id)
            )
    except ConnectionOAuthNotConfiguredError as exc:
        raise _not_configured(str(exc)) from exc
    if result is None:
        raise ApiError(status.HTTP_404_NOT_FOUND, "connection_not_found", "Connection not found.")
    return ConnectionDisconnect(connection_id=result.connection.id, revocation=result.revocation)
