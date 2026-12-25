"""User OAuth connection routes and public callback handoff for MCP servers."""

from __future__ import annotations

import asyncio
from typing import Annotated, cast

from fastapi import APIRouter, Path, Query, status
from fastapi.responses import HTMLResponse
from mcp.shared.auth import OAuthClientInformationFull

from agentflow_core.agents.mcp_user_connections import member_can_connect_server
from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.auth_failures import is_infrastructure_failure
from agentflow_core.app.authorization import HUMAN_MEMBER, authorize
from agentflow_core.app.endpoints.mcp_server_contracts import (
    CurrentUser,
    McpOauthFlow,
    McpOauthFlowCompletion,
    McpOauthFlowStart,
    McpOauthFlowStatus,
    McpServerIdPath,
    _is_mcp_admin,
    _load_server,
    _permission_denied,
    _require_user_principal,
)
from agentflow_core.app.endpoints.mcp_server_provisioning import (
    _import_mcp_discovery,
    _invalidate_mcp_catalog_caches,
    invalidate_tool_registry_after_committed_mcp_mutation,
)
from agentflow_core.config.settings import local_development_features_enabled
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.session import DbSession
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.scoped_runtime import runtime_resource_is_enabled
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.integrations.action_completion import (
    IntegrationActionConflict,
    IntegrationActionNotFound,
    bind_integration_action_flow,
)
from agentflow_core.integrations.mcp_projection_refresh import activate_projected_oauth_grant
from agentflow_core.mcp.client import McpDiscoveryResult
from agentflow_core.mcp.credentials import McpCredentialRecord, headers_for_credential
from agentflow_core.mcp.errors import McpClientError
from agentflow_core.mcp.notifications import McpServiceError
from agentflow_core.mcp.oauth_config import oauth_callback_url, oauth_completion_origins
from agentflow_core.mcp.oauth_flow import (
    McpOauthFlowError,
    McpOauthProviderUnavailableError,
    client_metadata_document,
    exchange_authorization_pending_completion,
    get_oauth_flow_status,
    mark_oauth_flow_failed,
    peek_oauth_completion_url,
    peek_oauth_state,
    start_authorization,
    tenant_from_direct_callback_state,
    validate_authorization_response_issuer,
    validate_redirect_uri,
)
from agentflow_core.mcp.service import McpService
from agentflow_core.mcp_contract import (
    McpServerRecord,
    validate_https_url,
)
from agentflow_core.oauth.handoff import oauth_callback_failure_page, oauth_handoff_page
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.db_session import write_scope

router = APIRouter()
oauth_callback_router = APIRouter(tags=["mcp-oauth"])
logger = get_logger()
MCP_OAUTH_HANDOFF_MESSAGE_TYPE = "agentflow.mcp_oauth.callback"


async def _complete_user_oauth_projection(
    *,
    server: McpServerRecord,
    credential: McpCredentialRecord,
    user_id: str,
    headers: dict[str, str],
) -> tuple[McpCredentialRecord, McpDiscoveryResult]:
    """Store neutral catalog metadata and one grant's access projection atomically."""
    if credential.oauth_grant_id is None:
        raise McpServiceError("OAuth credential is missing its grant identity")
    discovery = await McpService.discover_url(server.endpoint_url, headers=headers)
    # Boundary: two transactions around a catalog import and cache invalidation that must see the first commit.
    async with write_scope(await get_database(), None) as raw_session:
        db_session = cast(DbSession, raw_session)
        await McpService.merge_user_discovery_into_catalog(
            server.id,
            discovery=discovery,
            session=db_session,
            expected_server=server,
        )
        await McpService.replace_user_tool_access(
            server_id=server.id,
            user_id=user_id,
            credential_grant_id=credential.oauth_grant_id,
            discovery=discovery,
            session=db_session,
        )
    # A fresh follow-up must see provisioned definitions before the grant is made active.
    await _import_mcp_discovery(server=server, actor_user_id=user_id)
    await _invalidate_mcp_catalog_caches(server.id)

    async with write_scope(await get_database(), None) as session:
        activated_credential = await activate_projected_oauth_grant(session, server=server, credential=credential)
    return activated_credential, discovery


async def _disable_failed_user_oauth_grant(*, server: McpServerRecord, credential: McpCredentialRecord) -> None:
    """Best-effort fail closed without disabling a newer concurrent reconnect."""
    if credential.oauth_grant_id is None:
        return
    try:
        await McpService.set_oauth_grant_needs_reauth(
            server_id=server.id,
            credential_id=credential.id,
            oauth_grant_id=credential.oauth_grant_id,
        )
    except Exception:  # noqa: BLE001 - preserve the original callback/exchange failure
        logger.exception("Failed to disable unusable MCP OAuth grant", event="mcp.oauth.grant_disable_failed")


def _oauth_redirect_uri() -> str:
    try:
        return oauth_callback_url()
    except ValueError as exc:
        logger.warning(
            "MCP OAuth callback URL is not configured", event="mcp.oauth_callback_unconfigured", exc_info=True
        )
        raise ApiError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            ErrorCode.MCP_OAUTH_NOT_CONFIGURED,
            "MCP OAuth is not configured: the OAuth callback URL is missing or invalid.",
            {"error": redact_text(str(exc), max_chars=500)},
        ) from exc


def _oauth_completion_url(completion_url: str, *, tenant_id: str | None = None) -> str:
    try:
        allowed_origins = oauth_completion_origins(tenant_id=tenant_id)
    except (ValueError, RuntimeError) as exc:
        logger.warning(
            "MCP OAuth completion origins are not configured", event="mcp.oauth_origins_unconfigured", exc_info=True
        )
        raise ApiError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            ErrorCode.MCP_OAUTH_NOT_CONFIGURED,
            "MCP OAuth is not configured: set MCP_OAUTH_COMPLETION_ORIGINS to the allowed completion origins.",
            {"error": redact_text(str(exc), max_chars=500)},
        ) from exc
    try:
        validated = validate_redirect_uri(
            completion_url,
            allowed_origins_raw=allowed_origins,
        )
        if not local_development_features_enabled():
            validated = validate_https_url(validated, field_name="completion_url")
    except (McpOauthFlowError, ValueError) as exc:
        raise ApiError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.MCP_OAUTH_COMPLETION_URL_INVALID, redact_text(str(exc))
        ) from exc
    return validated


@router.post(
    "/mcp-servers/{mcp_server_id}/oauth-flows",
    response_model=McpOauthFlow,
    status_code=status.HTTP_201_CREATED,
    summary="Start the caller's OAuth connection to the server",
    responses=api_error_responses(403, 404, 409, 422, 503),
)
async def start_mcp_oauth_flow(
    mcp_server_id: McpServerIdPath,
    body: McpOauthFlowStart,
    current_user: Annotated[
        AuthenticatedPrincipal, authorize(HUMAN_MEMBER, detail="User MCP OAuth flows require a user principal.")
    ],
) -> McpOauthFlow:
    """Start a user-owned OAuth flow.

    The provider redirects to AgentFlow's callback (``/mcp/oauth/callback``), which hands the code to
    ``completion_url``; the app then completes the flow as the signed-in user.
    """
    server = await _load_server(mcp_server_id)
    if not runtime_resource_is_enabled(
        current_user, resource_type="mcp_server", resource_id=server.id, resource_name=server.name
    ):
        raise _permission_denied("This MCP server is not available in the current context.")
    if not server.available:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.MCP_SERVER_UNAVAILABLE,
            f"MCP server '{server.name}' is not available.",
            {"mcp_server_id": server.id},
        )
    if server.auth_type != "oauth":
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.MCP_SERVER_NOT_OAUTH,
            f"MCP server '{server.name}' does not use OAuth.",
            {"mcp_server_id": server.id},
        )
    if not await _is_mcp_admin(current_user) and not await member_can_connect_server(server.id, current_user):
        raise _permission_denied("This MCP server is not assigned to an available agent.")
    redirect_uri = _oauth_redirect_uri()
    completion_url = _oauth_completion_url(body.completion_url, tenant_id=current_user.tenant_name)
    try:
        result = await start_authorization(
            server=server,
            credential_scope="user",
            user_id=current_user.user_id,
            redirect_uri=redirect_uri,
            completion_url=completion_url,
            direct_callback_tenant=current_user.tenant_name,
            requested_scopes=body.scopes,
        )
    except (McpOauthFlowError, McpServiceError) as exc:
        raise ApiError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.MCP_OAUTH_FAILED, redact_text(str(exc))
        ) from exc
    if body.integration_action_id is not None:
        try:
            await bind_integration_action_flow(
                request_id=body.integration_action_id, flow_id=result.state, principal=current_user, server_id=server.id
            )
        except IntegrationActionNotFound as exc:
            raise ApiError(
                404, ErrorCode.INTEGRATION_ACTION_NOT_FOUND, "Integration action request was not found"
            ) from exc
        except IntegrationActionConflict as exc:
            raise ApiError(409, ErrorCode.INTEGRATION_ACTION_CONFLICT, str(exc)) from exc
    return McpOauthFlow(authorization_url=result.authorization_url, flow_id=result.state, expires_at=result.expires_at)


@router.get(
    "/mcp-servers/{mcp_server_id}/oauth-flows/{flow_id}",
    response_model=McpOauthFlowStatus,
    summary="Get the status of the caller's OAuth connection flow",
    responses=api_error_responses(403, 404),
)
async def get_mcp_oauth_flow(
    mcp_server_id: McpServerIdPath,
    flow_id: Annotated[str, Path(description="The flow id returned when the flow started")],
    current_user: CurrentUser,
) -> McpOauthFlowStatus:
    _require_user_principal(current_user, "MCP OAuth flow status requires a user principal.")
    await _load_server(mcp_server_id)
    binding = await get_oauth_flow_status(state=flow_id)
    if binding is None or binding.server_id != str(mcp_server_id):
        raise ApiError(
            status.HTTP_404_NOT_FOUND, ErrorCode.MCP_OAUTH_FLOW_NOT_FOUND, "MCP OAuth flow not found or expired."
        )
    if binding.user_id != current_user.user_id or binding.credential_scope != "user":
        raise _permission_denied("Only the initiating user can view this MCP OAuth flow.")
    return McpOauthFlowStatus(status=binding.flow_status)


@oauth_callback_router.get(
    "/mcp/oauth/client-metadata",
    response_model=OAuthClientInformationFull,
    response_model_exclude_none=True,
    summary="Public OAuth client metadata for MCP connections",
)
async def mcp_oauth_client_metadata() -> OAuthClientInformationFull:
    return client_metadata_document(_oauth_redirect_uri())


@oauth_callback_router.get(
    "/mcp/oauth/callback",
    response_class=HTMLResponse,
    name="complete_direct_mcp_oauth_callback",
    summary="OAuth provider callback for MCP server connections",
)
async def complete_direct_mcp_oauth_callback(
    state: str = Query(...),
    code: str | None = Query(default=None),
    error: str | None = Query(default=None),
    iss: str | None = Query(default=None),
) -> HTMLResponse:
    """The OAuth provider redirect target for MCP server connections.

    Its URL is registered with OAuth providers and configured as ``MCP_OAUTH_PUBLIC_CALLBACK_URL``. The callback is
    unauthenticated, so it never accepts a grant: it hands ``code`` and the flow id to the app's completion URL, and
    ``POST /mcp-servers/{mcp_server_id}/oauth-flows/{flow_id}/complete`` accepts the grant only for the authenticated
    user who started the flow.
    """
    tenant = tenant_from_direct_callback_state(state)
    if tenant is None:
        return oauth_callback_failure_page()
    async with tenant_context(tenant):
        binding = await peek_oauth_state(state=state)
        if binding is None or binding.credential_scope != "user" or binding.user_id is None:
            return oauth_callback_failure_page()
        if error is not None or not code:
            await mark_oauth_flow_failed(
                state=state,
                reason="provider_denied" if error else "invalid_callback",
                only_unconsumed=True,
            )
            return oauth_callback_failure_page()
        try:
            await validate_authorization_response_issuer(state=state, issuer=iss)
        except McpOauthFlowError:
            await mark_oauth_flow_failed(state=state, reason="invalid_callback", only_unconsumed=True)
            return oauth_callback_failure_page()
        completion_url = await peek_oauth_completion_url(state=state)
        if completion_url is None:
            await mark_oauth_flow_failed(state=state, reason="invalid_callback", only_unconsumed=True)
            return oauth_callback_failure_page()
    return oauth_handoff_page(
        completion_url=completion_url,
        message_type=MCP_OAUTH_HANDOFF_MESSAGE_TYPE,
        fields={"mcp_server_id": binding.server_id, "flow_id": state, "code": code},
    )


def _completion_failure(exc: Exception) -> ApiError:
    """A provider or dependency that could not answer is a retryable 503; anything else failed the grant (422)."""
    if isinstance(exc, McpOauthProviderUnavailableError) or is_infrastructure_failure(exc):
        return ApiError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            ErrorCode.MCP_OAUTH_TEMPORARILY_UNAVAILABLE,
            "The MCP OAuth provider or a service it needs is temporarily unavailable. "
            "Start the connection again in a moment.",
        )
    return ApiError(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        ErrorCode.MCP_OAUTH_FAILED,
        "The MCP OAuth connection could not be completed. Start the connection again.",
    )


@router.post(
    "/mcp-servers/{mcp_server_id}/oauth-flows/{flow_id}/complete",
    response_model=McpOauthFlowStatus,
    summary="Complete the caller's OAuth connection with the provider's authorization code",
    responses=api_error_responses(403, 404, 409, 422, 503),
)
async def complete_mcp_oauth_flow(
    mcp_server_id: McpServerIdPath,
    flow_id: Annotated[str, Path(description="The flow id returned when the flow started")],
    body: McpOauthFlowCompletion,
    current_user: Annotated[
        AuthenticatedPrincipal, authorize(HUMAN_MEMBER, detail="MCP OAuth completion requires a user principal.")
    ],
) -> McpOauthFlowStatus:
    """Accept the grant only when the authenticated caller is the user who started the flow."""
    server = await _load_server(mcp_server_id)
    binding = await get_oauth_flow_status(state=flow_id)
    if binding is None or binding.server_id != str(mcp_server_id):
        raise ApiError(
            status.HTTP_404_NOT_FOUND, ErrorCode.MCP_OAUTH_FLOW_NOT_FOUND, "MCP OAuth flow not found or expired."
        )
    if binding.user_id != current_user.user_id or binding.credential_scope != "user":
        raise _permission_denied("Only the initiating user can complete this MCP OAuth flow.")
    if binding.flow_status != "pending":
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.MCP_OAUTH_FLOW_NOT_PENDING,
            f"MCP OAuth flow is already {binding.flow_status}.",
            {"status": binding.flow_status},
        )
    if server.auth_type != "oauth":
        await mark_oauth_flow_failed(state=flow_id, reason="invalid_callback", only_unconsumed=True)
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.MCP_SERVER_NOT_OAUTH,
            f"MCP server '{server.name}' does not use OAuth.",
            {"mcp_server_id": server.id},
        )
    completed_credential: McpCredentialRecord | None = None
    try:
        result = await exchange_authorization_pending_completion(
            server=server,
            credential_scope="user",
            user_id=current_user.user_id,
            code=body.code,
            state=flow_id,
            redirect_uri=binding.redirect_uri,
        )
        completed_credential = result.credential
        headers = headers_for_credential(
            result.credential,
            credential_scope="user",
            supports_async=False,
            tenant_id=current_user.tenant_name,
            tenant_context_header=server.tenant_context_header,
            allow_pending_projection=True,
        )
        async with asyncio.timeout(10):
            _, discovery = await _complete_user_oauth_projection(
                server=server,
                credential=result.credential,
                user_id=current_user.user_id,
                headers=headers,
            )
    except TimeoutError:
        logger.info(
            "MCP first discovery continues in the background",
            event="mcp.oauth.discovery_pending",
            data={"server_id": server.id},
        )
        return McpOauthFlowStatus(status="pending")
    except McpClientError as exc:
        if completed_credential is not None and exc.status_code != 401:
            logger.warning(
                "MCP first discovery will retry in the background",
                event="mcp.oauth.discovery_retry",
                data={"server_id": server.id, "error_type": type(exc).__name__},
            )
            return McpOauthFlowStatus(status="pending")
        if completed_credential is not None:
            await _disable_failed_user_oauth_grant(server=server, credential=completed_credential)
        await mark_oauth_flow_failed(
            state=flow_id, reason="exchange_failed", only_unconsumed=completed_credential is None
        )
        raise ApiError(
            422,
            ErrorCode.MCP_OAUTH_FAILED,
            "The MCP OAuth connection could not be completed. Start the connection again.",
        ) from exc
    except Exception as exc:
        logger.exception("MCP OAuth completion exchange failed", event="mcp.oauth.completion_exchange_failed")
        if completed_credential is not None:
            await _disable_failed_user_oauth_grant(server=server, credential=completed_credential)
        try:
            await mark_oauth_flow_failed(
                state=flow_id,
                reason="exchange_failed",
                only_unconsumed=completed_credential is None,
            )
        except Exception:
            logger.exception(
                "Failed to persist terminal MCP OAuth flow failure", event="mcp.oauth.failure_persist_failed"
            )
        raise _completion_failure(exc) from exc
    try:
        invalidate_tool_registry_after_committed_mcp_mutation("mcp oauth completion")
    except Exception:
        logger.exception(
            "MCP OAuth completed but tool registry invalidation failed", event="mcp.oauth.registry_invalidation_failed"
        )
    return McpOauthFlowStatus(status="completed")
