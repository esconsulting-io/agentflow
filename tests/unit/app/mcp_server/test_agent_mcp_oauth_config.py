"""Startup gate: agent MCP refuses to run where requests would need a verified runtime scope it cannot supply."""

from __future__ import annotations

import pytest

from app.mcp_server.oauth.config import load_oauth_server_config
from config import settings as settings_module


def test_unscoped_installation_loads() -> None:
    assert load_oauth_server_config().auth0_client_id == "auth0-client"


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
    monkeypatch.setattr(settings_module.settings, name, value)

    with pytest.raises(RuntimeError, match=f"not supported on scoped installations.*{name}"):
        load_oauth_server_config()
