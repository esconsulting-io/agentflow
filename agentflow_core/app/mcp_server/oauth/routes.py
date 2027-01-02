"""OAuth 2.1 authorization server for agent MCP servers.

Flow: ``/oauth/authorize`` validates the client and request, then sends the browser to the configured identity provider
carrying a signed transaction ticket as ``state``. ``/oauth/callback/oidc`` exchanges the provider's code, resolves the
user and tenant, checks the user may use the exposed agent, and renders a consent page. ``POST /oauth/consent`` creates
the grant and returns a single-use code to the client. ``/oauth/token`` redeems codes (PKCE S256) and rotates refresh
tokens. The deprecated ``AGENT_MCP_AUTH0_*`` settings use ``/oauth/callback/auth0`` instead; only the callback of the
configured login answers.

Until the client and redirect URI are validated every error is an HTML page, never a redirect (no open redirect).
Transaction tickets are bound to an HttpOnly browser cookie, so a flow cannot be finished in another browser.
"""

from __future__ import annotations

from functools import partial
import re
import time
from typing import Final
from urllib.parse import urlencode, urlsplit, urlunsplit
from uuid import NAMESPACE_URL, uuid4, uuid5

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse, RedirectResponse, Response
import jwt
from starlette.datastructures import ImmutableMultiDict

from agentflow_core.agent_mcp.contract import (
    ASK_AGENT_TOOL,
    AUTHORIZATION_SERVER_METADATA_PATH,
    INBOX_MCP_PATH,
    INBOX_SCOPE,
    INBOX_SCOPES,
    MCP_ROUTE_PREFIX,
    MCP_SCOPE,
    OFFLINE_ACCESS_SCOPE,
    PUBLIC_ID_RE,
    READ_SCOPE,
    RUN_SCOPE,
    SUPPORTED_SCOPES,
    McpResource,
    agent_mcp_resource_url,
)
from agentflow_core.agent_mcp.grant_service import (
    AgentMcpGrant,
    GrantAuthorizationError,
    GrantRejected,
    create_grant_with_code,
    get_enabled_exposure_by_public_id,
    redeem_authorization_code,
    revoke_grant,
    revoke_grant_by_refresh_token,
    rotate_refresh_token,
)
from agentflow_core.agent_mcp.tokens import (
    McpTokenError,
    hash_opaque_token,
    is_valid_pkce_verifier,
    mint_access_token,
    new_opaque_token,
    opaque_token_tenant,
    verify_access_token,
)
from agentflow_core.app.endpoints.request_context import (
    resolve_request_tool_context_admin,
    set_resolved_request_tool_context,
)
from agentflow_core.app.endpoints.shared import get_agent_by_id
from agentflow_core.app.mcp_server.delegation import (
    current_grant_permissions,
    encrypt_upstream_token,
    end_upstream_session,
)
from agentflow_core.app.mcp_server.oauth.clients import (
    ClientError,
    ClientMetadataError,
    ClientRegistration,
    describe_redirect_destination,
    redirect_uri_allowed_by_policy,
    redirect_uri_matches_registration,
    register_dcr_client,
    resolve_client,
)
from agentflow_core.app.mcp_server.oauth.config import (
    AUTH0_CALLBACK_PATH,
    OIDC_CALLBACK_PATH,
    OAuthServerConfig,
    load_oauth_server_config,
)
from agentflow_core.app.mcp_server.oauth.pages import consent_page, error_page
from agentflow_core.app.mcp_server.oauth.tickets import (
    BINDING_COOKIE_NAME,
    BINDING_COOKIE_PATH,
    TRANSACTION_TTL_SECONDS,
    TicketError,
    binding_hash,
    binding_matches,
    is_well_formed_binding,
    new_binding_value,
    sign_ticket,
    verify_ticket,
)
from agentflow_core.app.mcp_server.oauth.upstream import (
    UpstreamLoginError,
    exchange_upstream_code,
    resolve_upstream_user,
    upstream_authorize_url,
)
from agentflow_core.config.settings import settings
from agentflow_core.database.connection import set_current_tenant
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()

router = APIRouter(tags=["agent-mcp-oauth"], include_in_schema=False)

AUTHORIZE_PATH: Final = "/oauth/authorize"
CONSENT_PATH: Final = "/oauth/consent"
TOKEN_PATH: Final = "/oauth/token"
REVOCATION_PATH: Final = "/oauth/revoke"
REGISTRATION_PATH: Final = "/oauth/register"
AUTHORIZATION_CODE_TTL_SECONDS: Final = 60

_CODE_CHALLENGE_RE: Final = re.compile(r"^[A-Za-z0-9_-]{43}$")
_STATE_MAX_LENGTH: Final = 1024
_NO_STORE: Final = {"Cache-Control": "no-store", "Pragma": "no-cache"}


class _DuplicateParameter(Exception):
    pass


def _single_params(source: ImmutableMultiDict, names: tuple[str, ...]) -> dict[str, str | None]:
    """RFC 6749 §3.1: a parameter must not appear more than once. Empty values count as absent."""
    values: dict[str, str | None] = {}
    for name in names:
        found = source.getlist(name)
        if len(found) > 1:
            raise _DuplicateParameter(name)
        value = found[0] if found else None
        if value is not None and not isinstance(value, str):
            raise _DuplicateParameter(name)
        values[name] = value or None
    return values


def _parse_resource(resource: str, issuer: str) -> McpResource | None:
    """Accept only exact canonical URLs at the configured origin."""
    if settings.DECISION_INBOX_ENABLED and resource == f"{issuer}{INBOX_MCP_PATH}":
        return McpResource(public_id=None)
    prefix = f"{issuer}{MCP_ROUTE_PREFIX}/"
    if not resource.startswith(prefix):
        return None
    public_id = resource.removeprefix(prefix)
    if not PUBLIC_ID_RE.match(public_id) or agent_mcp_resource_url(issuer, public_id) != resource:
        return None
    return McpResource(public_id)


def _granted_scope(requested: str | None, *, inbox: bool) -> str | None:
    """Only the addressed resource may define the default and permitted scopes."""
    if requested is None:
        return INBOX_SCOPE if inbox else MCP_SCOPE
    names = requested.split(" ")
    allowed = INBOX_SCOPES if inbox else SUPPORTED_SCOPES
    if not set(names) <= set(allowed) or not set(names) - {OFFLINE_ACCESS_SCOPE}:
        return None
    return " ".join(dict.fromkeys(names))


def _with_query(uri: str, params: dict[str, str | None]) -> str:
    parts = urlsplit(uri)
    extra = urlencode({key: value for key, value in params.items() if value is not None})
    query = f"{parts.query}&{extra}" if parts.query else extra
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _redirect_error(
    config: OAuthServerConfig,
    *,
    redirect_uri: str,
    state: str | None,
    error: str,
    description: str,
    status_code: int = status.HTTP_302_FOUND,
) -> RedirectResponse:
    target = _with_query(
        redirect_uri, {"error": error, "error_description": description, "state": state, "iss": config.issuer}
    )
    return RedirectResponse(target, status_code=status_code, headers=_NO_STORE)


def _oauth_error(error: str, description: str, *, status_code: int = status.HTTP_400_BAD_REQUEST) -> JSONResponse:
    return JSONResponse({"error": error, "error_description": description}, status_code=status_code, headers=_NO_STORE)


@router.get(AUTHORIZATION_SERVER_METADATA_PATH)
async def authorization_server_metadata() -> JSONResponse:
    """RFC 8414 metadata, including CIMD support so Claude identifies itself by metadata URL."""
    config = load_oauth_server_config()
    issuer = config.issuer
    return JSONResponse(
        {
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}{AUTHORIZE_PATH}",
            "token_endpoint": f"{issuer}{TOKEN_PATH}",
            "revocation_endpoint": f"{issuer}{REVOCATION_PATH}",
            "registration_endpoint": f"{issuer}{REGISTRATION_PATH}",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "revocation_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": [*SUPPORTED_SCOPES, INBOX_SCOPE]
            if settings.DECISION_INBOX_ENABLED
            else list(SUPPORTED_SCOPES),
            "authorization_response_iss_parameter_supported": True,
            "client_id_metadata_document_supported": True,
        },
        headers={"Cache-Control": "public, max-age=300"},
    )


_AUTHORIZE_PARAMS: Final = (
    "response_type",
    "client_id",
    "redirect_uri",
    "state",
    "scope",
    "code_challenge",
    "code_challenge_method",
    "resource",
)


async def _revalidate_redirect(config: OAuthServerConfig, client_id: str, redirect_uri: str) -> ClientRegistration:
    # Metadata and deployment policy can change independently while login or consent is open.
    # Another callback may still qualify, so always check the one this browser chose.
    if not redirect_uri_allowed_by_policy(redirect_uri, config.allowed_redirect_uris):
        raise ClientError("The redirect_uri is no longer permitted.")
    client = await resolve_client(client_id, allowed_redirect_uris=config.allowed_redirect_uris)
    if not redirect_uri_matches_registration(redirect_uri, client.redirect_uris):
        raise ClientError("The redirect_uri is not registered for this client.")
    return client


@router.get(AUTHORIZE_PATH)
async def authorize(request: Request) -> Response:
    config = load_oauth_server_config()
    try:
        params = _single_params(request.query_params, _AUTHORIZE_PARAMS)
    except _DuplicateParameter as exc:
        return error_page(f"The authorization request repeats the '{exc}' parameter.")
    client_id, redirect_uri = params["client_id"], params["redirect_uri"]
    if client_id is None or redirect_uri is None:
        return error_page("The authorization request is missing client_id or redirect_uri.")
    try:
        client = await resolve_client(client_id, allowed_redirect_uris=config.allowed_redirect_uris)
    except ClientError as exc:
        return error_page(exc.description)
    if not (
        redirect_uri_matches_registration(redirect_uri, client.redirect_uris)
        and redirect_uri_allowed_by_policy(redirect_uri, config.allowed_redirect_uris)
    ):
        return error_page("The redirect_uri is not registered for this client.")

    # The redirect URI is trusted from here on: errors go back to the client.
    state = params["state"]
    if state is not None and len(state) > _STATE_MAX_LENGTH:
        return error_page("The state parameter is too long.")

    def fail(error: str, description: str) -> RedirectResponse:
        return _redirect_error(config, redirect_uri=redirect_uri, state=state, error=error, description=description)

    if params["response_type"] != "code":
        return fail("unsupported_response_type", "response_type must be 'code'")
    code_challenge = params["code_challenge"]
    if (
        params["code_challenge_method"] != "S256"
        or code_challenge is None
        or not _CODE_CHALLENGE_RE.match(code_challenge)
    ):
        return fail("invalid_request", "PKCE with code_challenge_method=S256 is required")
    resource = params["resource"]
    target = _parse_resource(resource, config.issuer) if resource is not None else None
    if target is None:
        return fail("invalid_target", "resource must be the URL of an AgentFlow MCP server")
    scope = _granted_scope(params["scope"], inbox=target.is_inbox)
    if scope is None:
        allowed = INBOX_SCOPES if target.is_inbox else SUPPORTED_SCOPES
        return fail("invalid_scope", f"Supported scopes: {' '.join(allowed)}")

    existing_binding = request.cookies.get(BINDING_COOKIE_NAME)
    binding = existing_binding if is_well_formed_binding(existing_binding) else new_binding_value()
    if binding is None:
        raise RuntimeError("authorize binding was just resolved")
    ticket = sign_ticket(
        "authorize",
        {
            "client_id": client.client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": code_challenge,
            "scope": scope,
            "resource": resource,
            "public_id": target.public_id,
            "binding": binding_hash(binding),
        },
        ttl_seconds=TRANSACTION_TTL_SECONDS,
    )
    try:
        login_url = await upstream_authorize_url(config, state=ticket)
    except UpstreamLoginError as exc:
        return fail("temporarily_unavailable", exc.description)
    response = RedirectResponse(login_url, status_code=302, headers=_NO_STORE)
    response.set_cookie(
        BINDING_COOKIE_NAME,
        binding,
        max_age=TRANSACTION_TTL_SECONDS,
        path=BINDING_COOKIE_PATH,
        secure=config.secure_cookies,
        httponly=True,
        samesite="lax",
    )
    return response


async def agent_name_if_accessible(principal: AuthenticatedPrincipal, agent_id: str) -> str | None:
    """Apply the normal API agent-access rule for this user; ``None`` when the agent is hidden from them."""

    is_tenant_admin = await resolve_request_tool_context_admin(principal)
    set_resolved_request_tool_context(current_user=principal, credentials=None, is_tenant_admin=is_tenant_admin)
    try:
        agent = await get_agent_by_id(agent_id)
    except HTTPException as exc:
        if exc.status_code in {status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND}:
            return None
        raise
    if agent._db_agent_id != agent_id:
        return None
    return agent.name


def _client_label(client: ClientRegistration) -> str:
    if client.kind == "cimd":
        name = client.client_name or client.verified_host or client.client_id
        return f"{name} ({client.verified_host})" if client.client_name else name
    return f"{client.client_name or 'An MCP client'} (unverified)"


@router.get(OIDC_CALLBACK_PATH)
async def oidc_callback(request: Request) -> Response:
    return await _upstream_callback(request, callback_path=OIDC_CALLBACK_PATH)


@router.get(AUTH0_CALLBACK_PATH)
async def auth0_callback(request: Request) -> Response:
    """The callback registered at Auth0 by deployments that still use the deprecated ``AGENT_MCP_AUTH0_*`` settings."""
    return await _upstream_callback(request, callback_path=AUTH0_CALLBACK_PATH)


async def _upstream_callback(request: Request, *, callback_path: str) -> Response:
    config = load_oauth_server_config()
    if callback_path != config.upstream.callback_path:
        return error_page("This sign-in address is not in use.", status_code=status.HTTP_404_NOT_FOUND)
    try:
        params = _single_params(request.query_params, ("state", "code", "error"))
    except _DuplicateParameter:
        return error_page("The sign-in response is malformed.")
    if params["state"] is None:
        return error_page("The sign-in response is missing its state.")
    try:
        txn = verify_ticket("authorize", params["state"], expiring=True)
    except TicketError:
        return error_page("This sign-in attempt has expired or is invalid. Start the connection again.")
    if not binding_matches(txn, request.cookies.get(BINDING_COOKIE_NAME)):
        return error_page(
            "This sign-in was started in a different browser or the session expired. Start the connection again.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    target = _parse_resource(txn["resource"], config.issuer)
    if target is None or target.public_id != txn["public_id"]:
        return error_page("This MCP server is no longer available.")
    redirect_uri, state = txn["redirect_uri"], txn.get("state")
    try:
        client = await _revalidate_redirect(config, txn["client_id"], redirect_uri)
    except ClientError as exc:
        return error_page(exc.description)

    def deny(description: str, *, error: str = "access_denied") -> RedirectResponse:
        return _redirect_error(config, redirect_uri=redirect_uri, state=state, error=error, description=description)

    if params["error"] is not None or params["code"] is None:
        return deny("The user did not complete sign-in")
    try:
        upstream_tokens = await exchange_upstream_code(config, params["code"])
        user = await resolve_upstream_user(config, upstream_tokens)
    except UpstreamLoginError as exc:
        return deny(exc.description, error="temporarily_unavailable" if exc.retryable else "access_denied")

    if target.public_id is None:
        # The legacy Auth0 exception for a different trusted issuer applies only to existing agent sign-in.
        if user.login_issuer != config.upstream.recorded_issuer:
            return deny("Sign in with the configured identity provider to connect your decision inbox")
        agent_name = None
        agent_id = None
        consented_tools = ()
        granted_scope = txn["scope"]
    else:
        exposure = await get_enabled_exposure_by_public_id(target.public_id)
        agent_name = await agent_name_if_accessible(user.principal, exposure.agent_id) if exposure else None
        if exposure is None or agent_name is None:
            logger.info(
                "Agent MCP authorization denied: agent not available to user",
                event="agent_mcp.oauth.agent_unavailable",
                data={"tenant": user.tenant, "public_id": txn["public_id"]},
            )
            return deny("This agent is not available to your account")

        requested_scopes = set(txn["scope"].split())
        if MCP_SCOPE in requested_scopes:
            requested_scopes.remove(MCP_SCOPE)
            requested_scopes.add(READ_SCOPE)
            if ASK_AGENT_TOOL in exposure.enabled_tools:
                requested_scopes.add(RUN_SCOPE)
        if ASK_AGENT_TOOL not in exposure.enabled_tools:
            requested_scopes.discard(RUN_SCOPE)
        consented_tools = tuple(
            name
            for name in exposure.enabled_tools
            if (RUN_SCOPE in requested_scopes if name == ASK_AGENT_TOOL else READ_SCOPE in requested_scopes)
        )
        if not consented_tools:
            return deny("None of the requested capabilities are available on this agent")
        granted_scope = " ".join(name for name in SUPPORTED_SCOPES if name in requested_scopes)
        agent_id = exposure.agent_id
    # Every connection must renew from current user authority, including read-only grants. The consent ticket is
    # signed rather than secret, so it carries ciphertext only.
    upstream = (
        encrypt_upstream_token(upstream_tokens.refresh_token) if upstream_tokens.refresh_token is not None else None
    )
    if upstream is None:
        logger.warning(
            "The identity provider returned no refresh token, so this connection cannot be completed. Allow the "
            "refresh token grant for the agent MCP client there and request the scope that issues one",
            event="agent_mcp.oauth.no_upstream_refresh_token",
            data={"tenant": user.tenant, "public_id": target.public_id},
        )
    consent_ticket = sign_ticket(
        "consent",
        {
            **{key: txn[key] for key in ("client_id", "redirect_uri", "code_challenge", "scope", "resource")},
            "grant_id": str(uuid4()),
            "scope": granted_scope,
            "state": state,
            "public_id": target.public_id,
            "agent_id": agent_id,
            "client_name": client.client_name,
            "sub": user.subject,
            "login_issuer": user.login_issuer,
            "tenant": user.tenant,
            "email": user.email,
            "name": user.name,
            "permissions": list(user.permissions),
            "binding": txn["binding"],
            "upstream": upstream,
        },
        ttl_seconds=TRANSACTION_TTL_SECONDS,
    )
    return consent_page(
        ticket=consent_ticket,
        client_label=_client_label(client),
        destination=describe_redirect_destination(redirect_uri, client),
        agent_name=agent_name,
        user_label=user.email or user.name or user.subject,
        redirect_uri=redirect_uri,
        enabled_tools=consented_tools,
    )


@router.post(CONSENT_PATH)
async def consent(request: Request) -> Response:
    config = load_oauth_server_config()
    origin = request.headers.get("origin")
    if origin is not None and origin != f"{urlsplit(config.issuer).scheme}://{urlsplit(config.issuer).netloc}":
        return error_page("This approval did not come from the AgentFlow consent page.", status_code=403)
    try:
        params = _single_params(await request.form(), ("ticket", "decision"))
    except _DuplicateParameter:
        return error_page("The approval request is malformed.")
    if params["ticket"] is None:
        return error_page("The approval request is missing its ticket.")
    try:
        ticket = verify_ticket("consent", params["ticket"], expiring=True)
    except TicketError:
        return error_page("This approval has expired or is invalid. Start the connection again.")
    if not binding_matches(ticket, request.cookies.get(BINDING_COOKIE_NAME)):
        return error_page(
            "This approval was opened in a different browser or the session expired. Start the connection again.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    target = _parse_resource(ticket["resource"], config.issuer)
    if target is None or target.public_id != ticket["public_id"]:
        return error_page("This MCP server is no longer available.")
    redirect_uri, state = ticket["redirect_uri"], ticket.get("state")
    try:
        await _revalidate_redirect(config, ticket["client_id"], redirect_uri)
    except ClientError as exc:
        return error_page(exc.description)
    decision = params["decision"]
    if decision not in ("approve", "deny"):
        return error_page("The approval decision is missing.")
    if decision == "deny":
        return _redirect_error(
            config,
            redirect_uri=redirect_uri,
            state=state,
            error="access_denied",
            description="The user denied the request",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    if target.public_id is None and ticket.get("login_issuer") != config.upstream.recorded_issuer:
        return error_page("The sign-in provider has changed. Start the connection again.")
    # A page opened on an older server has no grant id. Derive one from its signed header and payload so
    # retries of that ticket hit the same primary key even across servers and different signature encodings.
    approval_id = ticket.get("grant_id")
    if approval_id is None:
        approval_id = str(uuid5(NAMESPACE_URL, params["ticket"].rsplit(".", 1)[0]))
    tenant = ticket["tenant"]
    set_current_tenant(tenant)
    code = new_opaque_token(tenant)
    grant_id = await create_grant_with_code(
        grant_id=approval_id,
        public_id=ticket["public_id"],
        agent_id=ticket["agent_id"],
        user_id=ticket["sub"],
        # Absent from a ticket signed before AgentFlow recorded it; redeeming the code then records the issuer.
        login_issuer=ticket.get("login_issuer"),
        user_email=ticket["email"],
        user_name=ticket["name"],
        user_permissions=tuple(ticket["permissions"]),
        client_id=ticket["client_id"],
        client_name=ticket["client_name"],
        redirect_uri=redirect_uri,
        scope=ticket["scope"],
        code_hash=hash_opaque_token(code),
        code_challenge=ticket["code_challenge"],
        code_ttl_seconds=AUTHORIZATION_CODE_TTL_SECONDS,
        upstream_refresh_token_encrypted=ticket.get("upstream"),
    )
    if grant_id is None:
        return _redirect_error(
            config,
            redirect_uri=redirect_uri,
            state=state,
            error="access_denied",
            description="This approval was already used or the server is no longer available",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    logger.info(
        "Agent MCP grant approved",
        event="agent_mcp.oauth.grant_approved",
        data={"tenant": tenant, "grant_id": grant_id, "agent_id": ticket["agent_id"]},
    )
    target = _with_query(redirect_uri, {"code": code, "state": state, "iss": config.issuer})
    response = RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER, headers=_NO_STORE)
    response.delete_cookie(BINDING_COOKIE_NAME, path=BINDING_COOKIE_PATH)
    return response


def _is_form_request(request: Request) -> bool:
    content_type = request.headers.get("content-type", "")
    return content_type.split(";", 1)[0].strip().lower() == "application/x-www-form-urlencoded"


_TOKEN_PARAMS: Final = (
    "grant_type",
    "client_id",
    "client_secret",
    "code",
    "redirect_uri",
    "code_verifier",
    "refresh_token",
    "resource",
    "scope",
)


def _token_response(config: OAuthServerConfig, grant: AgentMcpGrant, *, tenant: str, refresh_token: str) -> Response:
    access_token, expires_in = mint_access_token(
        resource=McpResource(grant.public_id).url(config.issuer),
        subject=grant.user_id,
        tenant=tenant,
        public_id=grant.public_id,
        grant_id=grant.id,
        client_id=grant.client_id,
        scope=" ".join(name for name in grant.scope.split() if name != OFFLINE_ACCESS_SCOPE),
        email=grant.user_email,
        name=grant.user_name,
        permissions=grant.user_permissions,
        login_issuer=config.upstream.issuer,
    )
    return JSONResponse(
        {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": expires_in,
            **({"refresh_token": refresh_token} if OFFLINE_ACCESS_SCOPE in grant.scope.split() else {}),
            "scope": grant.scope,
        },
        headers=_NO_STORE,
    )


@router.post(TOKEN_PATH)
async def token(request: Request) -> Response:
    config = load_oauth_server_config()
    if not _is_form_request(request):
        return _oauth_error("invalid_request", "The token request must be application/x-www-form-urlencoded")
    try:
        params = _single_params(await request.form(), _TOKEN_PARAMS)
    except _DuplicateParameter as exc:
        return _oauth_error("invalid_request", f"The '{exc}' parameter must not be repeated")
    if params["client_secret"] is not None or request.headers.get("authorization") is not None:
        return _oauth_error(
            "invalid_client", "Only public clients (token_endpoint_auth_method=none) are supported", status_code=401
        )
    grant_type, client_id = params["grant_type"], params["client_id"]
    if grant_type is None or client_id is None:
        return _oauth_error("invalid_request", "grant_type and client_id are required")
    target = None
    if params["resource"] is not None:
        target = _parse_resource(params["resource"], config.issuer)
        if target is None:
            return _oauth_error("invalid_target", "resource must be the URL of an AgentFlow MCP server")

    if grant_type == "authorization_code":
        code, redirect_uri, verifier = params["code"], params["redirect_uri"], params["code_verifier"]
        if code is None or redirect_uri is None or verifier is None:
            return _oauth_error("invalid_request", "code, redirect_uri and code_verifier are required")
        if not is_valid_pkce_verifier(verifier):
            return _oauth_error("invalid_request", "code_verifier is malformed")
        tenant = opaque_token_tenant(code)
        if tenant is None:
            return _oauth_error("invalid_grant", "The authorization code is invalid, expired, or already used")
        set_current_tenant(tenant)
        refresh_token = new_opaque_token(tenant)
        try:
            grant = await redeem_authorization_code(
                code_hash=hash_opaque_token(code),
                client_id=client_id,
                redirect_uri=redirect_uri,
                resource=target,
                code_verifier=verifier,
                refresh_token_hash=hash_opaque_token(refresh_token),
                refresh_ttl_seconds=config.refresh_token_ttl_seconds,
                authorize=partial(current_grant_permissions, config=config, tenant=tenant),
            )
        except GrantAuthorizationError as exc:
            return _oauth_error(
                "temporarily_unavailable" if exc.retryable else "invalid_grant",
                exc.description,
                status_code=503 if exc.retryable else 400,
            )
        except GrantRejected:
            return _oauth_error("invalid_grant", "The authorization code is invalid, expired, or already used")
    elif grant_type == "refresh_token":
        presented = params["refresh_token"]
        if presented is None:
            return _oauth_error("invalid_request", "refresh_token is required")
        requested_scope = params["scope"]
        if requested_scope is not None:
            inbox = (
                target.is_inbox
                if target
                else settings.DECISION_INBOX_ENABLED and INBOX_SCOPE in requested_scope.split()
            )
            if _granted_scope(requested_scope, inbox=inbox) is None:
                return _oauth_error("invalid_scope", "The requested scope is not supported for this resource")
        tenant = opaque_token_tenant(presented)
        if tenant is None:
            return _oauth_error("invalid_grant", "The refresh token is invalid, expired, or revoked")
        set_current_tenant(tenant)
        refresh_token = new_opaque_token(tenant)
        try:
            grant = await rotate_refresh_token(
                refresh_token_hash=hash_opaque_token(presented),
                client_id=client_id,
                resource=target,
                requested_scope=requested_scope,
                login_issuer=config.upstream.recorded_issuer,
                new_refresh_token_hash=hash_opaque_token(refresh_token),
                refresh_ttl_seconds=config.refresh_token_ttl_seconds,
                authorize=partial(current_grant_permissions, config=config, tenant=tenant),
            )
        except GrantAuthorizationError as exc:
            return _oauth_error(
                "temporarily_unavailable" if exc.retryable else "invalid_grant",
                exc.description,
                status_code=503 if exc.retryable else 400,
            )
        except GrantRejected:
            return _oauth_error("invalid_grant", "The refresh token is invalid, expired, or revoked")
    else:
        return _oauth_error("unsupported_grant_type", "grant_type must be authorization_code or refresh_token")

    logger.info(
        f"Agent MCP tokens issued ({grant_type})",
        event="agent_mcp.oauth.tokens_issued",
        data={"tenant": tenant, "grant_id": grant.id, "grant_type": grant_type},
    )
    return _token_response(config, grant, tenant=tenant, refresh_token=refresh_token)


@router.post(REVOCATION_PATH)
async def revoke(request: Request) -> Response:
    """RFC 7009. Unknown, expired, or foreign tokens still return 200 so the endpoint reveals nothing."""
    load_oauth_server_config()
    if not _is_form_request(request):
        return _oauth_error("invalid_request", "The revocation request must be application/x-www-form-urlencoded")
    try:
        params = _single_params(await request.form(), ("token", "token_type_hint", "client_id"))
    except _DuplicateParameter as exc:
        return _oauth_error("invalid_request", f"The '{exc}' parameter must not be repeated")
    presented, client_id = params["token"], params["client_id"]
    if presented is None or client_id is None:
        return _oauth_error("invalid_request", "token and client_id are required")
    if params["token_type_hint"] not in (None, "access_token", "refresh_token"):
        return _oauth_error("unsupported_token_type", "token_type_hint must be access_token or refresh_token")

    tenant = opaque_token_tenant(presented)
    if tenant is not None:
        set_current_tenant(tenant)
        revoked = await revoke_grant_by_refresh_token(
            refresh_token_hash=hash_opaque_token(presented), client_id=client_id
        )
        await end_upstream_session(revoked)
        return Response(status_code=200, headers=_NO_STORE)
    try:
        audience = jwt.decode(presented, options={"verify_signature": False}).get("aud")
        if isinstance(audience, str):
            claims = verify_access_token(presented, resource=audience)
            set_current_tenant(claims.tenant)
            revoked = await revoke_grant(grant_id=claims.grant_id, client_id=client_id)
            await end_upstream_session(revoked)
    except (jwt.InvalidTokenError, McpTokenError):
        pass
    return Response(status_code=200, headers=_NO_STORE)


@router.post(REGISTRATION_PATH)
async def register(request: Request) -> Response:
    """RFC 7591 stateless registration: the client_id is a signed record of the validated metadata."""
    config = load_oauth_server_config()
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        return _oauth_error("invalid_client_metadata", "The registration request must be application/json")
    try:
        document = await request.json()
    except ValueError:
        return _oauth_error("invalid_client_metadata", "The registration request is not valid JSON")
    try:
        client = register_dcr_client(document, allowed_redirect_uris=config.allowed_redirect_uris)
    except ClientMetadataError as exc:
        return _oauth_error(exc.error, exc.description)
    body: dict[str, object] = {
        "client_id": client.client_id,
        "client_id_issued_at": int(time.time()),
        "redirect_uris": list(client.redirect_uris),
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }
    if client.client_name is not None:
        body["client_name"] = client.client_name
    return JSONResponse(body, status_code=status.HTTP_201_CREATED, headers=_NO_STORE)
