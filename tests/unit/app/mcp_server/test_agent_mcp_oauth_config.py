"""Startup gate: which agent MCP sign-in configurations are refused, and which settings each one resolves to."""

from __future__ import annotations

import logging

from pydantic import SecretStr
import pytest

from agentflow_core.app.mcp_server.oauth.config import (
    UpstreamEndpoints,
    load_oauth_server_config,
    report_deprecated_login_settings,
)
from agentflow_core.config.settings import settings
from agentflow_core.utils.encryption import get_encryption_service
from tests.unit.app.mcp_server.agent_mcp_oauth_support import AUTH0_ISSUER, BASE_URL, OIDC_ISSUER

PUBLIC_TOKEN_URL = "https://idp.example.test/token"
ENDPOINT_SETTINGS = ("AGENT_MCP_OIDC_AUTHORIZATION_ENDPOINT", "AGENT_MCP_OIDC_TOKEN_ENDPOINT")


def test_oidc_login_uses_the_issuer_as_written_and_discovery_by_default() -> None:
    config = load_oauth_server_config()

    assert config.upstream_callback_url == f"{BASE_URL}/oauth/callback/oidc"
    login = config.upstream
    assert (login.issuer, login.client_id, login.client_secret.get_secret_value()) == (
        OIDC_ISSUER,
        "oidc-client",
        "oidc-secret",
    )
    assert (login.audience, login.scopes, login.endpoints) == (None, "openid profile email offline_access", None)


@pytest.mark.usefixtures("auth0_settings")
def test_deprecated_auth0_login_keeps_its_callback_and_paths_and_is_reported_once(caplog) -> None:
    config = load_oauth_server_config()
    with caplog.at_level(logging.WARNING):
        report_deprecated_login_settings()

    assert config.upstream_callback_url == f"{BASE_URL}/oauth/callback/auth0"
    assert config.upstream.endpoints == UpstreamEndpoints(
        authorization=f"{AUTH0_ISSUER}authorize", token=f"{AUTH0_ISSUER}oauth/token"
    )
    (warning,) = [r for r in caplog.records if getattr(r, "event", None) == "agent_mcp.oauth.config_deprecated"]
    assert warning.data == {
        "settings": [
            {"name": "AGENT_MCP_AUTH0_ISSUER", "replacement": "AGENT_MCP_OIDC_ISSUER"},
            {"name": "AGENT_MCP_AUTH0_CLIENT_ID", "replacement": "AGENT_MCP_OIDC_CLIENT_ID"},
            {"name": "AGENT_MCP_AUTH0_CLIENT_SECRET", "replacement": "AGENT_MCP_OIDC_CLIENT_SECRET"},
            {"name": "AGENT_MCP_AUTH0_AUDIENCE", "replacement": "AGENT_MCP_OIDC_AUDIENCE"},
        ]
    }


def test_the_oidc_login_reports_no_deprecated_setting(caplog) -> None:
    with caplog.at_level(logging.WARNING):
        report_deprecated_login_settings()

    assert [r for r in caplog.records if getattr(r, "event", None) == "agent_mcp.oauth.config_deprecated"] == []


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"AGENT_MCP_OIDC_ISSUER": None}, "requires AGENT_MCP_OIDC_ISSUER"),
        ({"AGENT_MCP_OIDC_ISSUER": "http://idp.example.test"}, "AGENT_MCP_OIDC_ISSUER"),
        ({"AGENT_MCP_OIDC_CLIENT_ID": None}, "requires AGENT_MCP_OIDC_CLIENT_ID"),
        ({"AGENT_MCP_OIDC_CLIENT_SECRET": None}, "requires AGENT_MCP_OIDC_CLIENT_SECRET"),
        ({"AGENT_MCP_OIDC_CLIENT_SECRET": SecretStr("")}, "requires AGENT_MCP_OIDC_CLIENT_SECRET"),
        ({"AGENT_MCP_OIDC_AUDIENCE": ""}, "requires AGENT_MCP_OIDC_AUDIENCE"),
        ({"AGENT_MCP_OIDC_SCOPES": "profile offline_access"}, "AGENT_MCP_OIDC_SCOPES must be .* including openid"),
        ({"AGENT_MCP_OIDC_SCOPES": "openid  profile"}, "AGENT_MCP_OIDC_SCOPES must be .* single spaces"),
        ({"AGENT_MCP_OIDC_TOKEN_ENDPOINT": PUBLIC_TOKEN_URL}, "Set both AGENT_MCP_OIDC_AUTHORIZATION_ENDPOINT and"),
        (
            {"AGENT_MCP_OIDC_AUTHORIZATION_ENDPOINT": "https://idp.example.test/authorize"},
            "Set both AGENT_MCP_OIDC_AUTHORIZATION_ENDPOINT and",
        ),
    ],
)
def test_an_incomplete_or_invalid_oidc_login_fails_startup_naming_the_setting(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, object], message: str
) -> None:
    for name, value in overrides.items():
        monkeypatch.setattr(settings, name, value)

    with pytest.raises(RuntimeError, match=message):
        load_oauth_server_config()


@pytest.mark.protected_behavior("agent-mcp-configured-endpoints-require-https")
@pytest.mark.parametrize("setting", ENDPOINT_SETTINGS)
@pytest.mark.parametrize(
    ("url", "accepted"),
    [
        pytest.param(PUBLIC_TOKEN_URL, True, id="public-https"),
        pytest.param("http://idp.example.test/token", False, id="public-http"),
        pytest.param("https://user:hunter2@idp.example.test/token", False, id="credentials-in-url"),
        pytest.param("ftp://idp.example.test/token", False, id="other-scheme"),
        # An operator may point at a provider inside the deployment's own network, as a trusted issuer's jwks_url may.
        pytest.param("http://keycloak:8080/token", True, id="private-http"),
    ],
)
def test_a_configured_endpoint_must_be_https_unless_its_host_is_private(
    monkeypatch: pytest.MonkeyPatch, setting: str, url: str, accepted: bool
) -> None:
    configured = {**dict.fromkeys(ENDPOINT_SETTINGS, PUBLIC_TOKEN_URL), setting: url}
    for name, value in configured.items():
        monkeypatch.setattr(settings, name, value)

    if accepted:
        assert load_oauth_server_config().upstream.endpoints == UpstreamEndpoints(*configured.values())
    else:
        with pytest.raises(RuntimeError, match=setting) as error:
            load_oauth_server_config()
        # A refused URL may hold a password, which must not reach the startup log.
        assert url not in str(error.value)
        assert "hunter2" not in str(error.value)


@pytest.mark.parametrize(
    "uri",
    [
        "http://app.example.test/callback",
        "https://app.example.test/callback#fragment",
        "https://user:hunter2@app.example.test/callback",
        "https://[app.example.test]/callback",
    ],
)
def test_a_refused_redirect_uri_is_identified_by_its_position(monkeypatch: pytest.MonkeyPatch, uri: str) -> None:
    monkeypatch.setattr(settings, "AGENT_MCP_ALLOWED_REDIRECT_URIS", f"https://ok.example.test/callback, {uri}")

    with pytest.raises(RuntimeError) as error:
        load_oauth_server_config()

    assert str(error.value) == (
        "AGENT_MCP_ALLOWED_REDIRECT_URIS[1] must be an https URL without credentials or a fragment"
    )


@pytest.mark.protected_behavior("agent-mcp-requires-an-encryption-key")
def test_startup_fails_without_a_key_to_encrypt_upstream_refresh_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENCRYPTION_KEY")
    monkeypatch.setattr(settings, "ENCRYPTION_KEY", None)
    get_encryption_service.cache_clear()

    with pytest.raises(RuntimeError, match="Agent MCP needs ENCRYPTION_KEY"):
        load_oauth_server_config()


@pytest.mark.protected_behavior("agent-mcp-refuses-scoped-installations")
@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("RUNTIME_SCOPE_PARTITIONING_ENABLED", True),
        ("AGENTFLOW_RUNTIME_AUTH_PROVIDER", "provider-a"),
        ("AGENTFLOW_SCOPE_DIRECTORY_PROVIDER", "provider-a"),
        ("AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "provider-a"),
    ],
)
def test_scoped_installations_fail_closed_at_startup(monkeypatch: pytest.MonkeyPatch, name: str, value: object) -> None:
    # A tenant-level MCP principal on a scoped installation would see tenant-wide KBs and skills.
    monkeypatch.setattr(settings, name, value)

    with pytest.raises(RuntimeError, match=f"not supported on scoped installations.*{name}"):
        load_oauth_server_config()
