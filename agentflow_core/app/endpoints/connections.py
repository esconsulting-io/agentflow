"""The signed-in member's connected provider accounts (``/connections``).

``oauth_callback_router`` serves the provider redirect target, ``GET /connections/oauth/callback``. It is
unauthenticated and never accepts a grant: it hands the code to the app page that started the flow, and
``POST /connections/oauth-flows/{flow_id}/complete`` accepts it only for the member who started the flow.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from agentflow_core.agent_catalog.access import agent_is_accessible
from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import CALLER_OWNED, authorize
from agentflow_core.app.endpoints.shared import get_agent_registry
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.config.settings import local_development_features_enabled, settings
from agentflow_core.connections.availability import ConnectionAvailability, agent_connection_availability
from agentflow_core.connections.oauth_broker import (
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
from agentflow_core.connections.providers import connection_provider_public_settings
from agentflow_core.connections.store import (
    MAX_CONNECTIONS_PAGE,
    ConnectionRecord,
    list_user_connections,
    list_user_connections_needing_attention,
)
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.integrations.action_completion import (
    IntegrationActionConflict,
    IntegrationActionNotFound,
    bind_integration_action_flow,
    complete_connection_action,
)
from agentflow_core.integrations.attention import list_integration_attention
from agentflow_core.oauth.handoff import oauth_callback_failure_page, oauth_handoff_page
from agentflow_core.oauth.protocol import OAuthOriginError, validate_url_in_origin_allowlist
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.provider_catalog.integrations import CONNECTION_PROVIDERS, connection_provider_display_name
from agentflow_core.security.redaction import redact_text
from agentflow_core.tools.tool import Tool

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
    status: Literal["active", "needs_reauth", "revoked", "disabled", "provider_disabled"] = Field(
        description=(
            "provider_disabled: this deployment no longer offers the provider; the account can only be disconnected "
            "and provider_display_name is the stored provider id."
        )
    )
    actions: list[Literal["reconnect", "disconnect"]] = Field(description="What the member can do with the account.")
    granted_capabilities: list[str]
    granted_scopes: list[str]
    offline: bool = Field(description="Whether the connection holds a refresh token.")
    token_expires_at: datetime | None
    created_at: datetime


class ConnectionProviderSummary(BaseModel):
    provider_id: str
    display_name: str
    description: str
    category: str
    icon: str = Field(description="UI icon key for the provider.")
    capabilities: list[str] = Field(description="Capabilities a connection flow can request, all read-only.")
    public_settings: dict[str, str] = Field(
        description=(
            "Non-secret settings the app needs to drive the provider's own UI, for example the Google Picker's "
            "picker_client_id, picker_app_id and picker_developer_key."
        )
    )


class ConnectionAttentionItem(BaseModel):
    connection_id: str
    provider_id: str
    provider_display_name: str
    account_label: str
    reason: Literal["needs_reauth"] = Field(description="The member must reconnect the account.")
    error_code: str | None = Field(description="The provider's error code that caused it, when one was given.")
    since: datetime


class ConnectionAttention(BaseModel):
    count: int
    items: list[ConnectionAttentionItem]
    integration_items: list[dict[str, JsonValue]] = Field(default_factory=list)
    integration_has_more: bool = False


class ConnectionRequirementAvailability(BaseModel):
    provider_id: str
    provider_display_name: str
    owner: Literal["user"] = Field(description="Whose account the tools act with.")
    capabilities: list[str] = Field(description="Every capability the agent's tools need from this provider.")
    tool_names: list[str] = Field(description="The agent's tools that need this provider account.")
    available: bool = Field(description="Whether the member's default account serves every capability listed.")
    reason: Literal["not_connected", "needs_reauth", "missing_capabilities", "disabled", "provider_disabled"] | None = (
        Field(description="Why the account is unavailable; null exactly when available is true.")
    )
    connection_id: str | None = Field(description="The member's default account for this provider, if any.")
    account_label: str | None


class AgentConnectionAvailability(BaseModel):
    agent_id: str
    requirements: list[ConnectionRequirementAvailability] = Field(description="One entry per provider, by id.")


class ConnectionOauthFlowStart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    integration_action_id: str | None = Field(
        default=None, pattern=r"^ia_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
    )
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
    revocation: Literal["revoked", "not_supported", "not_attempted", "failed"] = Field(
        description=(
            "Whether the provider revoked the grant (not_attempted: the deployment no longer offers the provider); "
            "the stored token is deleted in every case."
        )
    )


def _summary(record: ConnectionRecord) -> ConnectionSummary:
    offered = record.provider_id in CONNECTION_PROVIDERS
    reconnectable = offered and record.status != "disabled"
    return ConnectionSummary(
        id=record.id,
        provider_id=record.provider_id,
        provider_display_name=connection_provider_display_name(record.provider_id),
        label=record.label,
        external_account_id=record.external_account_id,
        is_default=record.is_default,
        status=record.status if offered else "provider_disabled",
        actions=["reconnect", "disconnect"] if reconnectable else ["disconnect"],
        granted_capabilities=list(record.granted_capabilities),
        granted_scopes=list(record.granted_scopes),
        offline=record.offline,
        token_expires_at=record.token_expires_at,
        created_at=record.created_at,
    )


def _availability(item: ConnectionAvailability) -> ConnectionRequirementAvailability:
    if item.reason == "no_personal_account":
        raise ValueError("Availability is computed for a signed-in member's own account")
    return ConnectionRequirementAvailability(
        provider_id=item.provider_id,
        provider_display_name=item.provider_display_name,
        owner=item.owner,
        capabilities=list(item.capabilities),
        tool_names=list(item.tool_names),
        available=item.available,
        reason=item.reason,
        connection_id=item.connection_id,
        account_label=item.account_label,
    )


@dataclass(frozen=True, slots=True)
class AgentTools:
    agent_id: str
    tools: tuple[Tool, ...]


async def accessible_agent_tools(
    agent_id: Annotated[str, Query(min_length=1, description="The agent whose tools' connection needs are checked")],
    current_user: CurrentUser,
) -> AgentTools:
    """The tools in the agent's loaded catalog, when the authenticated member may use the agent.

    Access is checked against the principal this request authenticated, not ambient context: 404 for an unknown
    agent, 403 for one the member may not use. Neither response names the agent's tools or requirements.
    """
    _require_member(current_user)
    agent = await get_agent_registry().get_agent_by_id(agent_id)
    if agent is None:
        raise ApiError(status.HTTP_404_NOT_FOUND, ErrorCode.AGENT_NOT_FOUND, "Agent not found.")
    if not agent_is_accessible(agent.name, current_user):
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.AGENT_USE_DENIED, "You cannot use this agent.")
    tools = tuple(tool for tool in agent.get_tools() if tool.role == ExecutionType.TOOL)
    for tool in tools:
        if not isinstance(tool, Tool):
            raise TypeError(f"Agent tool catalog entry {tool!r} is not a Tool")
    return AgentTools(agent_id=agent_id, tools=tools)


def _require_member(current_user: AuthenticatedPrincipal) -> str:
    if (
        current_user.principal_kind != "human"
        or current_user.is_runtime_session
        or current_user.identity.provider in {"slack", "teams"}
    ):
        raise ApiError(
            status.HTTP_403_FORBIDDEN,
            ErrorCode.CONNECTION_MEMBER_REQUIRED,
            "Connections belong to a signed-in member's own account.",
        )
    return current_user.user_id


def _not_configured(message: str) -> ApiError:
    return ApiError(
        status.HTTP_503_SERVICE_UNAVAILABLE, ErrorCode.CONNECTION_OAUTH_NOT_CONFIGURED, redact_text(message)
    )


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
            status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.CONNECTION_COMPLETION_URL_INVALID, redact_text(str(exc))
        ) from exc
    if urlsplit(validated).scheme != "https" and not local_development_features_enabled():
        raise ApiError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            ErrorCode.CONNECTION_COMPLETION_URL_INVALID,
            "completion_url must use https",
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


# Code-registered connection providers.
CONNECTION_PROVIDER_LIST_LIMIT = 100


@router.get(
    "/connections/providers",
    response_model=list[ConnectionProviderSummary],
    summary="List the providers members can connect accounts to",
    responses=api_error_responses(403),
)
async def list_connection_providers(
    current_user: CurrentUser,
    limit: Annotated[
        int, Query(ge=1, le=CONNECTION_PROVIDER_LIST_LIMIT, description="Most providers to return, by display name")
    ] = CONNECTION_PROVIDER_LIST_LIMIT,
) -> list[ConnectionProviderSummary]:
    _require_member(current_user)
    summaries: list[ConnectionProviderSummary] = []
    # Providers are code-registered manifests, so the cap applies to the sorted registry.
    for manifest in sorted(CONNECTION_PROVIDERS.values(), key=lambda item: item.display_name)[:limit]:
        spec = manifest.connection
        if spec is None:
            raise ValueError(f"Provider {manifest.provider_id!r} has no connection section")
        summaries.append(
            ConnectionProviderSummary(
                provider_id=manifest.provider_id,
                display_name=manifest.display_name,
                description=manifest.description,
                category=manifest.category,
                icon=spec.icon,
                capabilities=[capability.name for capability in spec.capabilities],
                public_settings=connection_provider_public_settings(manifest),
            )
        )
    return summaries


@router.get(
    "/connections/attention",
    response_model=ConnectionAttention,
    summary="The signed-in member's connections that need attention",
    responses=api_error_responses(403),
)
async def list_connections_needing_attention(
    current_user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=MAX_CONNECTIONS_PAGE)] = 50,
) -> ConnectionAttention:
    """The in-app "needs attention" notice: accounts a provider stopped accepting, which the member must reconnect
    before a chat or automation that uses them fails. An item clears when the member reconnects or disconnects.
    Accounts of providers the deployment no longer offers cannot be reconnected and are not listed."""
    owner_user_id = _require_member(current_user)
    async with (await get_database()).async_session_factory() as session:
        records = await list_user_connections_needing_attention(session, owner_user_id=owner_user_id, limit=limit)
    items = [
        ConnectionAttentionItem(
            connection_id=record.id,
            provider_id=record.provider_id,
            provider_display_name=connection_provider_display_name(record.provider_id),
            account_label=record.label,
            reason="needs_reauth",
            error_code=record.last_error_code,
            since=record.updated_at,
        )
        for record in records
        if record.provider_id in CONNECTION_PROVIDERS
    ]

    async with (await get_database()).async_session_factory() as session:
        integration_items, has_more = await list_integration_attention(
            session,
            principal=current_user,
            limit=min(limit, 100),
            exclude_connection_providers=frozenset(item.provider_id for item in items),
        )
    return ConnectionAttention(
        count=len(items) + len(integration_items),
        items=items,
        integration_items=integration_items,
        integration_has_more=has_more,
    )


@router.get(
    "/connections/availability",
    response_model=AgentConnectionAvailability,
    summary="Whether the signed-in member's accounts serve every connection an agent's tools need",
    responses=api_error_responses(403, 404, 422),
)
async def get_connection_availability(
    current_user: CurrentUser,
    agent: Annotated[AgentTools, Depends(accessible_agent_tools)],
) -> AgentConnectionAvailability:
    """One entry per provider the agent's tools require, merged across tools, with the reason an account is
    unusable. The agent's tools come from its loaded catalog; the member's accounts are read in one query."""
    owner_user_id = _require_member(current_user)
    async with (await get_database()).async_session_factory() as session:
        availability = await agent_connection_availability(session, owner_user_id=owner_user_id, tools=agent.tools)
    return AgentConnectionAvailability(
        agent_id=agent.agent_id, requirements=[_availability(item) for item in availability]
    )


@router.post(
    "/connections/oauth-flows",
    response_model=ConnectionOauthFlow,
    status_code=status.HTTP_201_CREATED,
    summary="Start connecting one of the signed-in member's provider accounts",
    responses=api_error_responses(403, 422, 503),
    dependencies=[authorize(CALLER_OWNED)],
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
        raise ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.CONNECTION_OAUTH_FAILED, str(exc)) from exc
    if body.integration_action_id is not None:
        try:
            await bind_integration_action_flow(
                request_id=body.integration_action_id,
                flow_id=started.flow_id,
                principal=current_user,
                provider_id=body.provider_id,
            )
        except IntegrationActionNotFound as exc:
            raise ApiError(
                404, ErrorCode.INTEGRATION_ACTION_NOT_FOUND, "Integration action request was not found"
            ) from exc
        except IntegrationActionConflict as exc:
            raise ApiError(409, ErrorCode.INTEGRATION_ACTION_CONFLICT, str(exc)) from exc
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
    dependencies=[authorize(CALLER_OWNED)],
)
async def complete_connection_oauth_flow(
    flow_id: Annotated[str, Path(description="The flow id returned when the flow started")],
    body: ConnectionOauthFlowCompletion,
    current_user: CurrentUser,
) -> ConnectionSummary:
    owner_user_id = _require_member(current_user)
    try:
        async with (await get_database()).async_session_factory() as session:
            record = await complete_connection_flow(
                session, on_connected=complete_connection_action, state=flow_id, code=body.code, user_id=owner_user_id
            )
    except ConnectionFlowForbiddenError as exc:
        raise ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.CONNECTION_OAUTH_FORBIDDEN, str(exc)) from exc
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
            ErrorCode.CONNECTION_OAUTH_FAILED,
            "The connection could not be completed. Start connecting again.",
        ) from exc
    return _summary(record)


@router.delete(
    "/connections/{connection_id}",
    response_model=ConnectionDisconnect,
    summary="Disconnect one of the signed-in member's accounts and revoke its grant at the provider",
    responses=api_error_responses(403, 404, 503),
    dependencies=[authorize(CALLER_OWNED)],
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
        raise ApiError(status.HTTP_404_NOT_FOUND, ErrorCode.CONNECTION_NOT_FOUND, "Connection not found.")
    return ConnectionDisconnect(connection_id=result.connection.id, revocation=result.revocation)
