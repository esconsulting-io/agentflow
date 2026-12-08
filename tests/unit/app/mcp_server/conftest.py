"""Settings shared by the agent MCP OAuth authorization-server tests."""

from __future__ import annotations

from pydantic import SecretStr
import pytest

from app.mcp_server.oauth import clients
from config.settings import settings
from framework.utils.encryption import get_encryption_service
from tests.unit.app.mcp_server.agent_mcp_oauth_support import AUTH0_ISSUER, BASE_URL, CLAUDE_CALLBACK


@pytest.fixture(autouse=True)
def oauth_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AGENT_MCP_PUBLIC_BASE_URL", BASE_URL)
    monkeypatch.setattr(settings, "AGENT_MCP_TOKEN_SECRET", SecretStr("s" * 48))
    monkeypatch.setattr(settings, "AGENT_MCP_AUTH0_ISSUER", AUTH0_ISSUER)
    monkeypatch.setattr(settings, "AGENT_MCP_AUTH0_CLIENT_ID", "auth0-client")
    monkeypatch.setattr(settings, "AGENT_MCP_AUTH0_CLIENT_SECRET", SecretStr("auth0-secret"))
    monkeypatch.setattr(settings, "AGENT_MCP_AUTH0_AUDIENCE", "https://api.example.test")
    monkeypatch.setattr(settings, "AGENT_MCP_ALLOWED_REDIRECT_URIS", CLAUDE_CALLBACK)
    monkeypatch.setattr(settings, "AGENT_MCP_ACCESS_TOKEN_TTL_SECONDS", 900)
    monkeypatch.setattr(settings, "AGENT_MCP_REFRESH_TOKEN_TTL_SECONDS", 3600)
    monkeypatch.setattr(
        clients,
        "_cimd_cache",
        clients.TtlLruCache(max_entries=clients.CIMD_CACHE_MAX_ENTRIES, ttl_seconds=clients.CIMD_CACHE_TTL_SECONDS),
    )
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
