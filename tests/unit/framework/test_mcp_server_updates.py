"""Characterization tests for ``McpService.update_server`` and the SQL writes in ``framework.mcp.server_updates``.

A fake session records every statement, so these pin the write order, parameters and refusals of a server update
without a database.
"""

from __future__ import annotations

from typing import Any, cast
import uuid

import pytest

from agentflow_core.mcp.notifications import McpServiceError
from agentflow_core.mcp.service import STORED_OAUTH_SECRET_REQUIRES_REPLACEMENT, McpService
from agentflow_core.mcp_contract import McpServerRecord

pytestmark = [pytest.mark.asyncio]


def _server(**overrides: Any) -> McpServerRecord:
    fields: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "name": "retail_demo",
        "display_name": "Retail Demo",
        "description": None,
        "endpoint_url": "https://mcpdemo.tools/mcp",
        "available": True,
        "auth_type": "oauth",
        "oauth_issuer": "https://issuer.example.com",
        "oauth_client_id": "client-a",
        "oauth_scopes": "read",
        "has_oauth_client_secret": True,
    }
    fields.update(overrides)
    return McpServerRecord(**fields)


class _Session:
    def __init__(self) -> None:
        self.executions: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> None:
        self.executions.append((" ".join(str(statement).split()), params or {}))

    def statements(self) -> list[str]:
        return [sql.split(" WHERE ")[0] for sql, _ in self.executions]


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The server ``get_server`` returns: ``current`` under the row lock, ``updated`` afterwards."""
    state: dict[str, Any] = {"current": _server(), "updated": None, "marked": []}

    async def _get_server(_server_id: str, *, session: Any = None, for_update: bool = False) -> Any:  # noqa: ARG001
        return state["current"] if for_update else state["updated"] or state["current"]

    async def _mark(server_id: str, *, catalog_status: str, session: Any = None) -> None:  # noqa: ARG001
        state["marked"].append((server_id, catalog_status))

    monkeypatch.setattr(McpService, "get_server", _get_server)
    monkeypatch.setattr(McpService, "mark_imported_tools_catalog_status", _mark)
    monkeypatch.setattr(
        "agentflow_core.mcp.service.encrypt_mcp_server_secret", lambda secret, **_kwargs: f"enc:{secret}"
    )
    return state


async def test_switching_oauth_to_none_clears_oauth_and_retires_credentials_in_order(stored: dict[str, Any]) -> None:
    session = _Session()
    current = stored["current"]

    updated = await McpService.update_server(current.id, auth_type="none", session=cast(Any, session))

    assert updated is current
    assert session.statements() == [
        "UPDATE mcp_servers SET display_name = :display_name, description = :description, icon = :icon, "
        "endpoint_url = :endpoint_url, available = :available, auth_type = :auth_type, "
        "trust_read_only_hints = :trust_read_only_hints, tenant_context_header = :tenant_context_header, "
        "oauth_issuer = :oauth_issuer, oauth_client_id = :oauth_client_id, oauth_scopes = :oauth_scopes, "
        "oauth_resource = :oauth_resource, oauth_client_secret_encrypted = CASE WHEN :rewrite_secret THEN "
        ":oauth_client_secret_encrypted ELSE oauth_client_secret_encrypted END, last_catalog = CASE WHEN "
        ":endpoint_changed THEN NULL ELSE last_catalog END, catalog_digest = CASE WHEN :endpoint_changed THEN NULL "
        "ELSE catalog_digest END, last_discovered_at = CASE WHEN :endpoint_changed THEN NULL ELSE "
        "last_discovered_at END, updated_at = :updated_at",
        "UPDATE mcp_credentials SET status = 'disabled', updated_at = :updated_at",
    ]
    params = session.executions[0][1]
    assert params["auth_type"] == "none"
    assert params["oauth_issuer"] is None
    assert params["oauth_client_id"] is None
    assert params["oauth_scopes"] is None
    assert params["oauth_resource"] is None
    assert params["rewrite_secret"] is True
    assert params["oauth_client_secret_encrypted"] is None
    assert params["endpoint_changed"] is False
    assert session.executions[1][1]["auth_type"] == "none"
    assert stored["marked"] == [(current.id, "needs_review")]


async def test_new_secret_rewrites_ciphertext_and_requires_reconnect(stored: dict[str, Any]) -> None:
    session = _Session()
    current = stored["current"]

    await McpService.update_server(
        current.id, oauth_client_id="client-b", oauth_client_secret="s3cret", session=cast(Any, session)
    )

    statements = session.statements()
    assert statements[0].startswith("UPDATE mcp_servers")
    assert statements[1:] == [
        "UPDATE mcp_credentials SET status = 'needs_reauth', updated_at = :updated_at",
        "UPDATE oauth_flow_states SET flow_status=:flow_status, failure_reason=:failure_reason, "
        "consumed_at=:consumed_at",
    ]
    params = session.executions[0][1]
    assert params["oauth_client_id"] == "client-b"
    assert params["rewrite_secret"] is True
    assert params["oauth_client_secret_encrypted"] == "enc:s3cret"
    assert stored["marked"] == []


async def test_endpoint_change_clears_catalog_and_marks_imported_tools(stored: dict[str, Any]) -> None:
    session = _Session()
    current = stored["current"]

    await McpService.update_server(
        current.id, endpoint_url="https://other.example.com/mcp", display_name="Renamed", session=cast(Any, session)
    )

    # The resource indicator defaults to the endpoint, so OAuth grants for the old endpoint go to re-auth.
    assert session.statements()[1:] == ["UPDATE mcp_credentials SET status = 'needs_reauth', updated_at = :updated_at"]
    params = session.executions[0][1]
    assert params["endpoint_changed"] is True
    assert params["display_name"] == "Renamed"
    assert params["rewrite_secret"] is False
    assert params["oauth_client_secret_encrypted"] is None
    assert stored["marked"] == [(current.id, "needs_review")]


async def test_changed_oauth_resource_sends_oauth_grants_to_reauth(stored: dict[str, Any]) -> None:
    session = _Session()
    current = stored["current"]

    await McpService.update_server(current.id, oauth_resource="https://api.example.com", session=cast(Any, session))

    assert session.statements()[1:] == ["UPDATE mcp_credentials SET status = 'needs_reauth', updated_at = :updated_at"]
    assert "credential_scope" not in session.executions[1][0]


async def test_client_change_without_secret_replacement_is_refused_before_any_write(stored: dict[str, Any]) -> None:
    session = _Session()

    with pytest.raises(McpServiceError, match=STORED_OAUTH_SECRET_REQUIRES_REPLACEMENT):
        await McpService.update_server(stored["current"].id, oauth_client_id="client-b", session=cast(Any, session))

    assert session.executions == []


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"auth_type": "kerberos"}, "auth_type is not supported"),
        ({"oauth_issuer": "http://insecure.example.com"}, "oauth_issuer"),
    ],
)
async def test_invalid_update_raises_service_error_before_any_write(
    stored: dict[str, Any], overrides: dict[str, Any], message: str
) -> None:
    session = _Session()

    with pytest.raises(McpServiceError, match=message):
        await McpService.update_server(stored["current"].id, session=cast(Any, session), **overrides)

    assert session.executions == []


async def test_missing_server_returns_none_without_writes(stored: dict[str, Any]) -> None:
    stored["current"] = None
    session = _Session()

    assert await McpService.update_server(str(uuid.uuid4()), display_name="x", session=cast(Any, session)) is None
    assert session.executions == []


async def test_updated_row_vanishing_under_lock_raises(stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    current = stored["current"]

    async def _get_server(_server_id: str, *, session: Any = None, for_update: bool = False) -> Any:  # noqa: ARG001
        return current if for_update else None

    monkeypatch.setattr(McpService, "get_server", _get_server)

    with pytest.raises(RuntimeError, match="disappeared while its row lock was held"):
        await McpService.update_server(current.id, display_name="x", session=cast(Any, _Session()))
