"""Grant lifecycle decisions: single-use PKCE-bound codes and rotating refresh tokens whose reuse revokes the grant.

The database is replaced by a scripted session at the ``tenant_write_scope`` boundary: each test supplies the locked
grant row the service reads and asserts the write it issues (revoke vs. issue/rotate). The SQL itself needs a real
Postgres integration test once migration 0375 lands.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from agentflow_core.agent_mcp import grant_service
from agentflow_core.agent_mcp.contract import McpResource
from agentflow_core.agent_mcp.grant_service import (
    GrantAuthority,
    GrantRejected,
    redeem_authorization_code,
    rotate_refresh_token,
)
from agentflow_core.agent_mcp.tokens import pkce_s256_challenge
from tests.unit.app.mcp_server.agent_mcp_oauth_support import OTHER_PUBLIC_ID, PUBLIC_ID

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
VERIFIER = "v" * 64
REDIRECT = "http://localhost:4567/callback"


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def first(self) -> Any:
        return self._rows[0] if self._rows else None

    def one(self) -> Any:
        assert len(self._rows) == 1
        return self._rows[0]


class _ScriptedSession:
    """``writes`` holds only committed UPDATEs: like a real transaction, an exception inside ``begin()`` drops them."""

    def __init__(self, results: list[list[Any]]) -> None:
        self._results = list(results)
        self._pending: list[tuple[str, dict[str, Any]]] = []
        self.writes: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, statement: Any, params: dict[str, Any]) -> _Result:
        sql = str(statement)
        if sql.lstrip().startswith("UPDATE"):
            self._pending.append((sql, params))
        return _Result(self._results.pop(0))

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        self._pending = []
        try:
            yield
        except BaseException:
            self._pending = []  # rollback
            raise
        self.writes.extend(self._pending)


def _grant_row(**overrides: Any) -> SimpleNamespace:
    mapping: dict[str, Any] = {
        "g_id": "grant-1",
        "g_resource_kind": "agent",
        "g_agent_id": "agent-1",
        "g_public_id": PUBLIC_ID,
        "g_user_id": "auth0|user-1",
        "g_login_issuer": "https://login.agentflow.test",
        "g_user_email": "user@acme.test",
        "g_user_name": "User One",
        "g_user_permissions": ["agents:read"],
        "g_client_id": "client-1",
        "g_client_name": "Claude Code",
        "g_redirect_uri": REDIRECT,
        "g_scope": "agentflow:mcp offline_access",
        "g_refresh_expires_at": NOW + timedelta(days=1),
        "g_created_at": NOW,
        "g_last_used_at": NOW,
        "g_revoked_at": None,
        "g_code_challenge": pkce_s256_challenge(VERIFIER),
        "g_code_expires_at": NOW + timedelta(seconds=30),
        "g_refresh_token_hash": "current-hash",
        "exposure_enabled": True,
        "exposure_public_id": PUBLIC_ID,
        "db_now": NOW,
    }
    mapping.update(overrides)
    return SimpleNamespace(_mapping=mapping)


@pytest.fixture
def scripted_session(monkeypatch: pytest.MonkeyPatch):
    holder: dict[str, _ScriptedSession] = {}

    def install(*results: list[Any]) -> _ScriptedSession:
        session = _ScriptedSession(list(results))

        @asynccontextmanager
        async def fake_write_scope(_session: object) -> AsyncIterator[_ScriptedSession]:
            async with session.begin():
                yield session

        monkeypatch.setattr(grant_service, "tenant_write_scope", fake_write_scope)
        holder["session"] = session
        return session

    return install


async def _current_authority(grant, _session):
    return GrantAuthority(permissions=grant.user_permissions, login_issuer=grant.login_issuer)


async def _redeem(**overrides: Any):
    arguments = {
        "code_hash": "code-hash",
        "client_id": "client-1",
        "redirect_uri": REDIRECT,
        "resource": McpResource(PUBLIC_ID),
        "code_verifier": VERIFIER,
        "refresh_token_hash": "new-refresh-hash",
        "refresh_ttl_seconds": 3600,
        "authorize": _current_authority,
    }
    arguments.update(overrides)
    return await redeem_authorization_code(**arguments)


async def test_code_redemption_issues_the_first_refresh_token(scripted_session) -> None:
    session = scripted_session([_grant_row()], [_grant_row()])

    grant = await _redeem()

    assert grant.id == "grant-1"
    [(sql, params)] = session.writes
    assert "refresh_token_hash = :refresh_token_hash" in sql
    assert "code_challenge = NULL" in sql
    assert params["refresh_token_hash"] == "new-refresh-hash"


@pytest.mark.parametrize(
    ("row_overrides", "call_overrides"),
    [
        pytest.param({"g_code_challenge": None, "g_code_expires_at": None}, {}, id="replayed-code"),
        pytest.param({}, {"code_verifier": "w" * 64}, id="bad-pkce"),
        pytest.param({}, {"redirect_uri": "http://localhost:4567/other"}, id="redirect-mismatch"),
        pytest.param({}, {"client_id": "client-2"}, id="client-mismatch"),
        pytest.param({}, {"resource": McpResource(OTHER_PUBLIC_ID)}, id="resource-mismatch"),
        pytest.param({"g_code_expires_at": NOW - timedelta(seconds=1)}, {}, id="expired-code"),
        pytest.param({"exposure_public_id": OTHER_PUBLIC_ID}, {}, id="exposure-recreated"),
        pytest.param({"exposure_enabled": False}, {}, id="exposure-disabled"),
    ],
)
async def test_rejected_code_redemption_revokes_the_grant_and_issues_nothing(
    scripted_session, row_overrides: dict[str, Any], call_overrides: dict[str, Any]
) -> None:
    session = scripted_session([_grant_row(**row_overrides)], [])

    with pytest.raises(GrantRejected):
        await _redeem(**call_overrides)

    [(sql, params)] = session.writes
    assert "revoked_at = COALESCE(revoked_at, now())" in sql
    assert "refresh_token_hash" not in sql
    assert params == {"id": "grant-1"}


async def test_unknown_code_is_rejected_without_writes(scripted_session) -> None:
    session = scripted_session([])

    with pytest.raises(GrantRejected):
        await _redeem()
    assert session.writes == []


async def _rotate(**overrides: Any):
    arguments = {
        "refresh_token_hash": "current-hash",
        "client_id": "client-1",
        "resource": McpResource(PUBLIC_ID),
        "new_refresh_token_hash": "next-hash",
        "refresh_ttl_seconds": 3600,
        "login_issuer": "https://login.agentflow.test",
        "authorize": _current_authority,
    }
    arguments.update(overrides)
    return await rotate_refresh_token(**arguments)


async def test_refresh_rotates_and_remembers_the_presented_token(scripted_session) -> None:
    session = scripted_session([_grant_row()], [_grant_row()])

    await _rotate()

    [(sql, params)] = session.writes
    assert "previous_refresh_token_hash = g.refresh_token_hash" in sql
    assert "refresh_token_hash = :new_hash" in sql
    assert params["new_hash"] == "next-hash"


async def test_reusing_a_rotated_refresh_token_revokes_the_grant(scripted_session) -> None:
    # The presented hash matched previous_refresh_token_hash: the current token is a different one.
    session = scripted_session([_grant_row(g_refresh_token_hash="newer-hash")], [])

    with pytest.raises(GrantRejected):
        await _rotate(refresh_token_hash="current-hash")

    [(sql, params)] = session.writes
    assert "revoked_at = COALESCE(revoked_at, now())" in sql
    assert params == {"id": "grant-1"}


@pytest.mark.parametrize(
    ("row_overrides", "call_overrides"),
    [
        pytest.param({"g_refresh_expires_at": NOW}, {}, id="expired"),
        pytest.param({}, {"client_id": "client-2"}, id="client-mismatch"),
        pytest.param({"exposure_public_id": OTHER_PUBLIC_ID}, {}, id="exposure-recreated"),
        pytest.param({"exposure_enabled": False}, {}, id="exposure-disabled"),
    ],
)
async def test_refresh_for_a_dead_or_foreign_grant_revokes_it(
    scripted_session, row_overrides: dict[str, Any], call_overrides: dict[str, Any]
) -> None:
    session = scripted_session([_grant_row(**row_overrides)], [])

    with pytest.raises(GrantRejected):
        await _rotate(**call_overrides)

    [(sql, _)] = session.writes
    assert "revoked_at" in sql


async def test_refresh_for_another_resource_is_rejected_without_revoking(scripted_session) -> None:
    session = scripted_session([_grant_row()])

    with pytest.raises(GrantRejected):
        await _rotate(resource=McpResource(OTHER_PUBLIC_ID))
    assert session.writes == []
