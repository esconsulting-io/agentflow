import pytest

from agentflow_core.app.middleware.public_routes import public_docs_enabled
from tests.fixtures.process_settings import configure_process_settings, reset_process_settings


@pytest.fixture(autouse=True)
def _reset_public_docs_cache():
    # public_docs_enabled() resolves the env once via functools.cache; each
    # test flips ENVIRONMENT/AGENTFLOW_ENABLE_PUBLIC_DOCS and needs a fresh read.
    public_docs_enabled.cache_clear()
    yield
    public_docs_enabled.cache_clear()


def test_public_docs_default_to_public_in_non_production(monkeypatch):
    reset_process_settings(monkeypatch, "AGENTFLOW_ENABLE_PUBLIC_DOCS")
    configure_process_settings(monkeypatch, ENVIRONMENT="test")

    assert public_docs_enabled() is True


def test_public_docs_default_to_protected_in_production(monkeypatch):
    reset_process_settings(monkeypatch, "AGENTFLOW_ENABLE_PUBLIC_DOCS")
    configure_process_settings(monkeypatch, ENVIRONMENT="prod")

    assert public_docs_enabled() is False


def test_public_docs_can_be_enabled_explicitly_in_production(monkeypatch):
    configure_process_settings(monkeypatch, ENVIRONMENT="prod")
    configure_process_settings(monkeypatch, AGENTFLOW_ENABLE_PUBLIC_DOCS="true")

    assert public_docs_enabled() is True


def test_customer_and_operator_routes_require_a_verified_principal():
    """Every API operation, at any path, must declare authentication or explicitly own an alternate trust boundary.

    Extension routes are held to the same rule when they mount
    (agentflow_core/extensions/api_routes.py, rulebook SEC-2).
    """
    from fastapi.routing import APIRoute

    from agentflow_core.app.asgi import app
    from agentflow_core.app.middleware.auth import get_current_principal, get_current_user

    alternate = {
        ("GET", "/"),  # Liveness banner; no tenant data.
        ("GET", "/health"),  # Liveness probe for load balancers and orchestrators.
        ("GET", "/ready"),  # Readiness probe; reports dependency status only.
        ("GET", "/api/v1/settings/defaults"),  # Static framework defaults.
        ("GET", "/api/v1/mcp/oauth/callback"),  # OAuth state check.
        ("GET", "/api/v1/mcp/oauth/client-metadata"),  # Public CIMD document, fetched by authorization servers.
        ("GET", "/api/v1/connections/oauth/callback"),  # Connection OAuth state and PKCE check.
        ("GET", "/api/v1/tenants"),  # Token-only tenant directory.
        ("GET", "/api/v1/scopes"),  # Verified membership or fixed tenant.
        ("POST", "/api/v1/auth/runtime/exchange"),  # Verifies the session exchange credential.
        ("POST", "/api/v1/slack/events"),
        ("POST", "/api/v1/slack/interactivity"),
        ("POST", "/api/v1/slack/tenants/{tenant_id}/events"),
        ("POST", "/api/v1/slack/tenants/{tenant_id}/interactivity"),
        ("POST", "/api/v1/slack/tenants/{tenant_id}/commands"),
        ("POST", "/api/v1/teams/tenants/{tenant_id}/bots/{bot_id}/messages"),
    }

    def verifies_principal(dependency):
        return dependency.call in (get_current_principal, get_current_user) or any(
            verifies_principal(child) for child in dependency.dependencies
        )

    missing = {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute)
        if not verifies_principal(route.dependant)
        for method in route.methods
    }
    assert missing == alternate


def test_agent_mcp_server_routes_own_their_oauth_trust_boundary():
    """The opt-in agent MCP server (AGENT_MCP_SERVER_ENABLED) mounts at the origin root and is AgentFlow's own OAuth
    authorization server, so no route takes an API principal. Each one is listed with the check it performs instead.
    """
    from fastapi.routing import APIRoute

    from agentflow_core.app.mcp_server.oauth.routes import router as oauth_router
    from agentflow_core.app.mcp_server.routes import router as mcp_router

    own_trust_boundary = {
        ("GET", "/.well-known/oauth-protected-resource/mcp/x/{public_id}"),  # RFC 9728 public metadata.
        ("GET", "/.well-known/oauth-authorization-server"),  # RFC 8414 public metadata.
        ("GET", "/mcp/x/{public_id}"),  # Verifies an audience-bound AgentFlow access token in the handler.
        ("POST", "/mcp/x/{public_id}"),
        ("DELETE", "/mcp/x/{public_id}"),
        ("GET", "/oauth/authorize"),  # Starts the upstream login; signed transaction state.
        ("GET", "/oauth/callback/auth0"),  # Verifies the signed transaction state and the upstream code.
        ("GET", "/oauth/callback/oidc"),  # Verifies the signed transaction state and the upstream code.
        ("POST", "/oauth/consent"),  # Verifies the signed consent transaction.
        ("POST", "/oauth/token"),  # Verifies the authorization code / refresh token and PKCE.
        ("POST", "/oauth/revoke"),  # RFC 7009: only revokes the presented token.
        ("POST", "/oauth/register"),  # RFC 7591 dynamic client registration.
    }

    served = {
        (method, route.path)
        for route in (*mcp_router.routes, *oauth_router.routes)
        if isinstance(route, APIRoute)
        for method in route.methods
    }
    assert served == own_trust_boundary
