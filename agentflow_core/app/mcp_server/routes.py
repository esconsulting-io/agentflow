"""HTTP surface for agent MCP servers (the OAuth protected resource).

``/mcp/x/{public_id}`` is an OAuth 2.1 protected resource (MCP authorization spec). AgentFlow is its authorization
server (``app.mcp_server.oauth``); access tokens are AgentFlow-signed and audience-bound to the exact resource URL.

Unauthenticated requests and the RFC 9728 metadata never touch the database, so neither reveals whether an exposure
exists. An authenticated request costs one exposure+grant query plus the normal principal and agent load. A valid
token whose grant was revoked or whose exposure was disabled or re-created gets a 401 ``invalid_token`` so the client
re-authorizes; an agent the user can no longer load is a 404. The MCP bearer token is never forwarded downstream.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agentflow_core.agent_mcp.contract import (
    ASK_AGENT_TOOL,
    GET_AGENT_RUN_TOOL,
    INBOX_MCP_PATH,
    INBOX_SCOPE,
    INBOX_SCOPES,
    MCP_ROUTE_PREFIX,
    MCP_SCOPE,
    MCP_SCOPES,
    PROTECTED_RESOURCE_METADATA_PREFIX,
    PUBLIC_ID_RE,
    READ_SCOPE,
    RUN_SCOPE,
    SUPPORTED_SCOPES,
    agent_mcp_resource_url,
    protected_resource_metadata_url,
)
from agentflow_core.agent_mcp.grant_service import get_active_grant_for_exposure, has_active_inbox_grant
from agentflow_core.agent_mcp.tokens import McpAccessClaims, McpTokenError, agent_mcp_issuer, verify_access_token
from agentflow_core.app.chat_only_access import require_full_member
from agentflow_core.app.endpoints.request_context import (
    resolve_request_tool_context_admin,
    set_resolved_request_tool_context,
)
from agentflow_core.app.endpoints.shared import get_agent_by_id
from agentflow_core.app.mcp_server.context import AGENT_MCP_SCOPE_KEY, AgentMcpRequestContext, bind_agent_mcp_runtime
from agentflow_core.app.mcp_server.inbox.server import INBOX_MCP_SCOPE_KEY, inbox_mcp_session_manager
from agentflow_core.app.mcp_server.server import agent_mcp_session_manager
from agentflow_core.app.middleware.auth.claims import place_tenant_claim, tenant_claim_path
from agentflow_core.app.middleware.auth.principals import build_user_principal
from agentflow_core.app.middleware.auth.tenant import _apply_tenant_context
from agentflow_core.app.middleware.auth.trust import user_trusted_issuers
from agentflow_core.config.agent_mcp_login import agent_mcp_login_issuer, is_agent_mcp_login_issuer
from agentflow_core.config.auth_issuers import issuer_key
from agentflow_core.config.settings import settings
from agentflow_core.context.tool_context import set_auth_principal
from agentflow_core.decision_requests.models import InboxContext
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment
from agentflow_core.security.redaction import exception_log_data

logger = get_logger()

router = APIRouter(tags=["agent-mcp"], include_in_schema=False)
inbox_router = APIRouter(tags=["inbox-mcp"], include_in_schema=False)

_RESOURCE_PATH = MCP_ROUTE_PREFIX + "/{public_id}"


class _ForwardToAsgi(Response):
    """Hand the raw request to an ASGI app after FastAPI-level authentication and context binding."""

    def __init__(self, app: ASGIApp, *, body: bytes | None = None) -> None:
        super().__init__()
        self._app = app
        self._body = body

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self._body is None:
            await self._app(scope, receive, send)
            return
        delivered = False

        async def receive_body() -> Message:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": self._body, "more_body": False}
            return await receive()

        await self._app(scope, receive_body, send)


def _allowed_origins() -> frozenset[str]:
    return frozenset(
        origin.strip().rstrip("/") for origin in settings.AGENT_MCP_ALLOWED_ORIGINS.split(",") if origin.strip()
    )


def _not_found() -> JSONResponse:
    return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content={"detail": "Not found"})


def _challenge_response(
    *,
    public_id: str | None,
    status_code: int,
    error: str | None,
    description: str,
    scopes: tuple[str, ...] = MCP_SCOPES,
) -> JSONResponse:
    if public_id is None:
        metadata = f"{agent_mcp_issuer()}{PROTECTED_RESOURCE_METADATA_PREFIX}{INBOX_MCP_PATH}"
        scopes = (INBOX_SCOPE,)
        reason = error or "missing_bearer"
        logger.info("Inbox MCP sign-in refused", event="decision_inbox.mcp.refused", data={"reason": reason})
        safe_increment("decision_inbox.mcp.refused", tags=[f"reason:{reason}"])
    else:
        metadata = protected_resource_metadata_url(agent_mcp_issuer(), public_id)
    params = []
    if error:
        params.append(f'error="{error}"')
        params.append(f'error_description="{description}"')
    params.append(f'resource_metadata="{metadata}"')
    params.append(f'scope="{" ".join(scopes)}"')
    return JSONResponse(
        status_code=status_code,
        content={"error": error or "unauthorized", "error_description": description},
        headers={"WWW-Authenticate": "Bearer " + ", ".join(params)},
    )


def _invalid_token(public_id: str | None, description: str = "The access token is invalid or expired") -> JSONResponse:
    return _challenge_response(public_id=public_id, status_code=401, error="invalid_token", description=description)


def _bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization") or ""
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token or token != token.strip():
        return None
    return token


@router.get(PROTECTED_RESOURCE_METADATA_PREFIX + _RESOURCE_PATH)
async def agent_mcp_protected_resource_metadata(public_id: str) -> Response:
    """RFC 9728 metadata. Served for any well-formed id without a lookup, so it reveals nothing about exposures."""
    if not PUBLIC_ID_RE.match(public_id):
        return _not_found()
    base_url = agent_mcp_issuer()
    return JSONResponse(
        content={
            "resource": agent_mcp_resource_url(base_url, public_id),
            "authorization_servers": [base_url],
            "scopes_supported": list(SUPPORTED_SCOPES),
            "bearer_methods_supported": ["header"],
            "resource_name": "AgentFlow agent",
        },
        headers={"Cache-Control": "public, max-age=300"},
    )


def _verify(request: Request, *, public_id: str | None, resource: str) -> McpAccessClaims | Response:
    """Verify the bearer token for exactly this resource. No I/O."""
    token = _bearer_token(request)
    if token is None:
        return _challenge_response(
            public_id=public_id, status_code=401, error=None, description="Authorization required"
        )
    try:
        claims = verify_access_token(token, resource=resource)
    except McpTokenError as exc:
        logger.info(
            "Agent MCP access token rejected",
            event="agent_mcp.token_rejected",
            data={"public_id": public_id, **exception_log_data(exc)},
        )
        return _invalid_token(public_id)
    if claims.public_id != public_id:
        return _invalid_token(public_id, "The access token was issued for another MCP server")
    if not is_agent_mcp_login_issuer(settings, claims.login_issuer):
        logger.info(
            "Agent MCP access token rejected: its user did not sign in at the configured identity provider",
            event="agent_mcp.token_rejected",
            data={"public_id": public_id, "login_issuer_recorded": claims.login_issuer is not None},
        )
        return _invalid_token(public_id)
    if public_id is None:
        if claims.scopes != {INBOX_SCOPE}:
            return _challenge_response(
                public_id=None,
                status_code=403,
                error="insufficient_scope",
                description=f"The {INBOX_SCOPE} scope is required",
            )
    elif not claims.scopes & {MCP_SCOPE, READ_SCOPE, RUN_SCOPE}:
        return _challenge_response(
            public_id=public_id,
            status_code=403,
            error="insufficient_scope",
            description=f"The {MCP_SCOPE} scope is required",
        )
    return claims


def _user_claims(claims: McpAccessClaims) -> dict[str, Any]:
    """User-token-shaped claims for the token's identity snapshot, so the principal matches the user's REST principal.

    The tenant goes where the upstream issuer's tenant claim path reads it.
    """
    issuer = agent_mcp_login_issuer(settings)
    user_claims: dict[str, Any] = {"iss": issuer, "sub": claims.subject, "permissions": list(claims.permissions)}
    entry = user_trusted_issuers().entry_for(issuer)
    place_tenant_claim(user_claims, claims.tenant, tenant_claim_path(entry.tenant_claim if entry is not None else None))
    if claims.email is not None:
        user_claims["email"] = claims.email
    if claims.name is not None:
        user_claims["name"] = claims.name
    return user_claims


async def _user_principal(claims: McpAccessClaims) -> AuthenticatedPrincipal:
    principal = await build_user_principal(_user_claims(claims), raw_token="", request=None)
    require_full_member(principal)
    # The MCP access token is audience-bound to this endpoint: it must never reach a downstream service.
    principal = principal.model_copy(update={"raw_token": None})
    set_auth_principal(principal)
    return principal


@router.api_route(_RESOURCE_PATH, methods=["GET", "POST", "DELETE"])
async def agent_mcp_endpoint(request: Request, public_id: str) -> Response:
    if not PUBLIC_ID_RE.match(public_id):
        return _not_found()
    origin = request.headers.get("origin")
    if origin is not None and origin.rstrip("/") not in _allowed_origins():
        # DNS-rebinding protection required by the MCP transport spec; native clients send no Origin.
        return JSONResponse(status_code=status.HTTP_403_FORBIDDEN, content={"detail": "Origin not allowed"})

    resource = agent_mcp_resource_url(agent_mcp_issuer(), public_id)
    verified = _verify(request, public_id=public_id, resource=resource)
    if isinstance(verified, Response):
        return verified
    claims = verified

    try:
        tenant = _apply_tenant_context(claims.tenant, invalid_detail="Invalid tenant")
    except HTTPException as exc:
        if exc.status_code >= 500:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
        return _invalid_token(public_id)

    active = await get_active_grant_for_exposure(public_id=public_id, grant_id=claims.grant_id)
    if active is None:
        # A verified token for this exact URL whose grant was revoked or whose exposure was disabled/re-created.
        # 401 (RFC 6750 invalid_token) makes the client re-authorize, which then explains why; a 404 would leave the
        # connector silently broken. The caller already proved it holds a token for this URL, so nothing leaks.
        return _invalid_token(public_id, "This authorization was revoked or the agent is no longer shared")
    exposure, grant = active
    if grant.user_id != claims.subject or grant.client_id != claims.client_id:
        return _invalid_token(public_id)
    # A grant that records no issuer is covered by the token's own, checked in ``_verify``.
    if grant.login_issuer is not None and not is_agent_mcp_login_issuer(settings, grant.login_issuer):
        logger.info(
            "Agent MCP access token rejected: its grant belongs to another identity provider",
            event="agent_mcp.token_rejected",
            data={"public_id": public_id, "grant_id": grant.id},
        )
        return _invalid_token(public_id)

    body: bytes | None = None
    grant_scopes = frozenset(grant.scope.split())
    # Legacy tokens represent the capabilities snapshotted by the grant migration, never the live exposure.
    granted_scopes = grant_scopes if MCP_SCOPE in claims.scopes else claims.scopes & grant_scopes
    if request.method == "POST" and RUN_SCOPE not in granted_scopes:
        body = await request.body()
        try:
            payload = await request.json()
        except ValueError:
            payload = None
        if (
            isinstance(payload, dict)
            and payload.get("method") == "tools/call"
            and isinstance(payload.get("params"), dict)
            and payload["params"].get("name") in {ASK_AGENT_TOOL, GET_AGENT_RUN_TOOL}
        ):
            return _challenge_response(
                public_id=public_id,
                status_code=403,
                error="insufficient_scope",
                description="Authorize agentflow:run to run this agent",
                scopes=(RUN_SCOPE,),
            )

    try:
        principal = await _user_principal(claims)
    except HTTPException as exc:
        if exc.status_code >= 500:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
        return _invalid_token(public_id)

    is_tenant_admin = await resolve_request_tool_context_admin(principal)
    set_resolved_request_tool_context(current_user=principal, credentials=None, is_tenant_admin=is_tenant_admin)
    try:
        agent = await get_agent_by_id(exposure.agent_id)
    except HTTPException as exc:
        if exc.status_code in {status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND}:
            return _not_found()
        raise
    if agent._db_agent_id != exposure.agent_id:
        return _not_found()

    context = AgentMcpRequestContext(
        tenant=tenant,
        agent_id=exposure.agent_id,
        agent=agent,
        principal=principal,
        is_tenant_admin=is_tenant_admin,
        exposure=exposure,
        grant_id=claims.grant_id,
        grant_user_id=grant.user_id,
        client_id=claims.client_id,
        resource=resource,
        available_tool_names=frozenset(agent.resolve_selected_tool_names(None)),
        granted_scopes=granted_scopes,
    )
    request.scope[AGENT_MCP_SCOPE_KEY] = context
    bind_agent_mcp_runtime(context)
    return _ForwardToAsgi(agent_mcp_session_manager.handle_request, body=body)


@inbox_router.get(PROTECTED_RESOURCE_METADATA_PREFIX + INBOX_MCP_PATH)
async def inbox_protected_resource_metadata() -> Response:
    issuer = agent_mcp_issuer()
    return JSONResponse(
        content={
            "resource": f"{issuer}{INBOX_MCP_PATH}",
            "authorization_servers": [issuer],
            "scopes_supported": list(INBOX_SCOPES),
            "bearer_methods_supported": ["header"],
            "resource_name": "Decision inbox",
        },
        headers={"Cache-Control": "no-store"},
    )


@inbox_router.api_route(INBOX_MCP_PATH, methods=["GET", "POST", "DELETE"])
async def inbox_mcp_endpoint(request: Request) -> Response:
    """Bind the signed-in person and their live connection for just this stateless MCP request."""
    origin = request.headers.get("origin")
    if origin is not None and origin.rstrip("/") not in _allowed_origins():
        return JSONResponse(status_code=status.HTTP_403_FORBIDDEN, content={"detail": "Origin not allowed"})
    claims = _verify(request, public_id=None, resource=f"{agent_mcp_issuer()}{INBOX_MCP_PATH}")
    if isinstance(claims, Response):
        return claims
    try:
        tenant = _apply_tenant_context(claims.tenant, invalid_detail="Invalid tenant")
        if claims.login_issuer is None or not await has_active_inbox_grant(
            grant_id=claims.grant_id,
            user_id=claims.subject,
            client_id=claims.client_id,
            login_issuer=issuer_key(claims.login_issuer),
        ):
            return _invalid_token(None)
        principal = await _user_principal(claims)
    except HTTPException as exc:
        if exc.status_code >= 500:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
        return _invalid_token(None)
    if (
        principal.tenant_name != tenant
        or principal.principal_kind != "human"
        or principal.runtime_budget_context is None
    ):
        return _invalid_token(None)

    set_resolved_request_tool_context(current_user=principal, credentials=None, is_tenant_admin=False)
    request.scope[INBOX_MCP_SCOPE_KEY] = InboxContext(
        tenant=tenant, principal=principal, connection_id=claims.grant_id, client_id=claims.client_id
    )
    # The MCP server receives an authenticated context, never a reusable bearer credential.
    request.scope["headers"] = [(k, v) for k, v in request.scope["headers"] if k.lower() != b"authorization"]
    return _ForwardToAsgi(inbox_mcp_session_manager.handle_request)
