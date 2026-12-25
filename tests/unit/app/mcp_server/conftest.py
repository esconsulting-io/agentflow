"""Settings shared by the agent MCP OAuth authorization-server tests."""

from __future__ import annotations

import httpx
from pydantic import SecretStr
import pytest

from agentflow_core.app.mcp_server.oauth import clients, upstream
from agentflow_core.config.agent_mcp_login import DEPRECATED_LOGIN_SETTINGS, OIDC_LOGIN_SETTINGS
from agentflow_core.config.settings import settings
from agentflow_core.security.oidc_discovery import OidcDiscoveryCache
from agentflow_core.utils.encryption import get_encryption_service
from tests.unit.app.mcp_server.agent_mcp_oauth_support import (
    AUTH0_ISSUER,
    BASE_URL,
    CLAUDE_CALLBACK,
    OIDC_ISSUER,
    IdentityProvider,
)


@pytest.fixture(autouse=True)
def oauth_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployed (not local development) server whose users sign in through ``AGENT_MCP_OIDC_*``."""
    monkeypatch.setattr(settings, "LOCAL_DEVELOPMENT", False)
    monkeypatch.setattr(settings, "AGENT_MCP_PUBLIC_BASE_URL", BASE_URL)
    monkeypatch.setattr(settings, "AGENT_MCP_TOKEN_SECRET", SecretStr("s" * 48))
    for name in (*OIDC_LOGIN_SETTINGS, *DEPRECATED_LOGIN_SETTINGS):
        monkeypatch.setattr(settings, name, type(settings).model_fields[name].default)
    monkeypatch.setattr(settings, "AGENT_MCP_OIDC_ISSUER", OIDC_ISSUER)
    monkeypatch.setattr(settings, "AGENT_MCP_OIDC_CLIENT_ID", "oidc-client")
    monkeypatch.setattr(settings, "AGENT_MCP_OIDC_CLIENT_SECRET", SecretStr("oidc-secret"))
    monkeypatch.setattr(settings, "AGENT_MCP_ALLOWED_REDIRECT_URIS", CLAUDE_CALLBACK)
    monkeypatch.setattr(settings, "AGENT_MCP_ACCESS_TOKEN_TTL_SECONDS", 900)
    monkeypatch.setattr(settings, "AGENT_MCP_REFRESH_TOKEN_TTL_SECONDS", 3600)
    monkeypatch.setattr(
        clients,
        "cimd_cache",
        clients.TtlLruCache(max_entries=clients.CIMD_CACHE_MAX_ENTRIES, ttl_seconds=clients.CIMD_CACHE_TTL_SECONDS),
    )
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()


@pytest.fixture(autouse=True)
def identity_provider(monkeypatch: pytest.MonkeyPatch) -> IdentityProvider:
    """The only upstream the code under test can reach: its discovery document and its back-channel endpoints."""
    provider = IdentityProvider()
    monkeypatch.setattr(
        upstream,
        "oidc_discovery",
        OidcDiscoveryCache(fetch=provider.fetch_discovery, allow_private_network=lambda: False),
    )
    monkeypatch.setattr(upstream, "upstream_transport", httpx.MockTransport(provider.answer))
    return provider


@pytest.fixture
def auth0_settings(oauth_settings: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same server configured only by the deprecated ``AGENT_MCP_AUTH0_*`` settings."""
    for name in ("AGENT_MCP_OIDC_ISSUER", "AGENT_MCP_OIDC_CLIENT_ID", "AGENT_MCP_OIDC_CLIENT_SECRET"):
        monkeypatch.setattr(settings, name, None)
    monkeypatch.setattr(settings, "AGENT_MCP_AUTH0_ISSUER", AUTH0_ISSUER)
    monkeypatch.setattr(settings, "AGENT_MCP_AUTH0_CLIENT_ID", "auth0-client")
    monkeypatch.setattr(settings, "AGENT_MCP_AUTH0_CLIENT_SECRET", SecretStr("auth0-secret"))
    monkeypatch.setattr(settings, "AGENT_MCP_AUTH0_AUDIENCE", "https://api.example.test")
