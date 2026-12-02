import pytest

from app.middleware.public_routes import public_docs_enabled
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
    """New API operations must declare authentication or explicitly own an alternate trust boundary."""
    from fastapi.routing import APIRoute

    from app.asgi import app
    from app.middleware.auth0_middleware import get_current_principal, get_current_user

    alternate = {
        ("GET", "/api/v1/settings/defaults"),  # Static framework defaults.
        ("GET", "/api/v1/mcp/oauth/callback"),  # OAuth state check.
        ("GET", "/api/v1/mcp/oauth/client-metadata"),  # Public CIMD document, fetched by authorization servers.
        ("GET", "/api/v1/connections/oauth/callback"),  # Connection OAuth state and PKCE check.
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
        if isinstance(route, APIRoute) and route.path.startswith(("/api/v1/", "/internal/"))
        if not verifies_principal(route.dependant)
        for method in route.methods
    }
    assert missing == alternate
