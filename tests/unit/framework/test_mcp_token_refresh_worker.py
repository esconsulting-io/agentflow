"""Unit tests for the background MCP OAuth token refresh worker.

Verifies the per-tenant scan selects the right rows via
``McpService.list_oauth_credentials_due_for_refresh`` and that per-credential
failures (transient and reauth-required) are logged and skipped without aborting
the scan.
"""

from __future__ import annotations

from typing import Any
import uuid

import pytest

from framework.mcp.credentials import McpCredentialRecord
from framework.mcp.models import McpServerRecord
from framework.mcp.service import McpService
from framework.mcp.token_refresh import McpReauthRequiredError, McpTokenRefreshError
from framework.workers import mcp_token_refresh_worker

pytestmark = pytest.mark.unit


def _server(server_id: str, **overrides: Any) -> McpServerRecord:
    payload: dict[str, Any] = {
        "id": server_id,
        "name": "retail_demo",
        "display_name": "Retail Demo",
        "description": None,
        "icon": None,
        "endpoint_url": "https://mcpdemo.tools/mcp",
        "status": "active",
        "allowed_credential_scopes": ("tenant", "user"),
        "default_credential_scope": "tenant",
    }
    payload.update(overrides)
    return McpServerRecord(**payload)


def _credential(server_id: str) -> McpCredentialRecord:
    return McpCredentialRecord(
        id=str(uuid.uuid4()),
        server_id=server_id,
        credential_scope="tenant",
        user_id=None,
        auth_type="oauth",
        encrypted_payload={"__type": "agentflow.encrypted_mcp_credentials.v1", "ciphertext": "x"},
        status="active",
        background_safe=True,
        refreshable=True,
    )


async def test_worker_refreshes_each_due_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    server_a, server_b = str(uuid.uuid4()), str(uuid.uuid4())
    cred_a = _credential(server_a)
    cred_b = _credential(server_b)
    refreshed: list[str] = []
    seen_within: list[int] = []

    async def _list_due(*, within_seconds: int, session=None):  # noqa: ANN001
        seen_within.append(within_seconds)
        return [cred_a, cred_b]

    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        return _server(server_id)

    async def _refresh(*, server, credential, reason, **_kwargs):  # noqa: ANN001
        refreshed.append(credential.id)
        return credential

    monkeypatch.setattr(McpService, "list_oauth_credentials_due_for_refresh", staticmethod(_list_due))
    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(mcp_token_refresh_worker, "refresh_oauth_credential", _refresh)

    count = await mcp_token_refresh_worker.poll_tenant("agentflow", lead_seconds=600)

    assert count == 2
    assert set(refreshed) == {cred_a.id, cred_b.id}
    assert seen_within == [600]


async def test_worker_continues_past_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    server_a, server_b, server_c = (str(uuid.uuid4()) for _ in range(3))
    cred_a = _credential(server_a)  # raises reauth (expected, logged at info)
    cred_b = _credential(server_b)  # raises transient (logged at warning)
    cred_c = _credential(server_c)  # succeeds
    refreshed: list[str] = []

    async def _list_due(*, within_seconds: int, session=None):  # noqa: ANN001
        return [cred_a, cred_b, cred_c]

    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        return _server(server_id)

    async def _refresh(*, server, credential, reason, **_kwargs):  # noqa: ANN001
        if credential.id == cred_a.id:
            raise McpReauthRequiredError(server_id=server.id, server_name=server.name, credential_scope="tenant")
        if credential.id == cred_b.id:
            raise McpTokenRefreshError("token endpoint unreachable")
        refreshed.append(credential.id)
        return credential

    monkeypatch.setattr(McpService, "list_oauth_credentials_due_for_refresh", staticmethod(_list_due))
    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(mcp_token_refresh_worker, "refresh_oauth_credential", _refresh)

    count = await mcp_token_refresh_worker.poll_tenant("agentflow")

    # Only the third credential refreshed; the scan continued past both failures.
    assert count == 1
    assert refreshed == [cred_c.id]


async def test_worker_no_due_credentials_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _list_due(*, within_seconds: int, session=None):  # noqa: ANN001
        return []

    async def _refresh(**_kwargs: Any) -> None:  # pragma: no cover - must not fire
        raise AssertionError("no refresh when nothing is due")

    monkeypatch.setattr(McpService, "list_oauth_credentials_due_for_refresh", staticmethod(_list_due))
    monkeypatch.setattr(mcp_token_refresh_worker, "refresh_oauth_credential", _refresh)

    assert await mcp_token_refresh_worker.poll_tenant("agentflow") == 0


async def test_worker_skips_missing_server(monkeypatch: pytest.MonkeyPatch) -> None:
    cred = _credential(str(uuid.uuid4()))

    async def _list_due(*, within_seconds: int, session=None):  # noqa: ANN001
        return [cred]

    async def _get_server(server_id: str, *, session=None):  # noqa: ANN001
        return None

    async def _refresh(**_kwargs: Any) -> None:  # pragma: no cover - must not fire
        raise AssertionError("no refresh when server is absent")

    monkeypatch.setattr(McpService, "list_oauth_credentials_due_for_refresh", staticmethod(_list_due))
    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(mcp_token_refresh_worker, "refresh_oauth_credential", _refresh)

    assert await mcp_token_refresh_worker.poll_tenant("agentflow") == 0
