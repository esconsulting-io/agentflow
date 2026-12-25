"""ask_agent: runs one agent turn as the signed-in user, deduplicates retries, and outlives a single MCP call.

Boundaries replaced: run persistence (an in-memory store with the run-service contract; its SQL is exercised against
Postgres in the live QA run), the chat pipeline (``execute_agent_chat``), and the identity provider.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from agentflow_core.agent_mcp.run_service import AgentMcpRun
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.app.mcp_server import delegation, tools
from agentflow_core.app.mcp_server.context import AgentMcpRequestContext
from agentflow_core.app.mcp_server.oauth.upstream import UpstreamDelegationError, UpstreamUser
from agentflow_core.utils.encryption import get_encryption_service
from tests.unit.app.mcp_server.agent_mcp_oauth_support import (
    AUTH0_ISSUER,
    OIDC_TOKEN_URL,
    TENANT,
    IdentityProvider,
)

USER_ID = "auth0|user-1"
GRANT_ID = "grant-1"


@dataclass
class _Runs:
    rows: dict[str, AgentMcpRun] = field(default_factory=dict)
    reuse: AgentMcpRun | None = None
    finished: list[dict[str, Any]] = field(default_factory=list)

    async def start_or_reuse_run(self, *, grant_id: str, request_key: str, conversation_id: str | None):
        if self.reuse is not None:
            return self.reuse, False
        run = AgentMcpRun(
            id=f"00000000-0000-4000-8000-{len(self.rows):012d}",
            grant_id=grant_id,
            conversation_id=conversation_id,
            status="running",
            result=None,
            stale=False,
        )
        self.rows[run.id] = run
        return run, True

    async def finish_run(self, *, run_id: str, status: str, conversation_id: str | None, result: dict[str, Any]):
        self.finished.append({"run_id": run_id, "status": status, "result": result})
        old = self.rows[run_id]
        self.rows[run_id] = AgentMcpRun(
            id=run_id, grant_id=old.grant_id, conversation_id=conversation_id, status=status, result=result, stale=False
        )

        return True

    async def get_run(self, *, run_id: str, grant_id: str) -> AgentMcpRun | None:
        run = self.rows.get(run_id)
        return run if run is not None and run.grant_id == grant_id else None


@dataclass
class _World:
    runs: _Runs
    chat_calls: list[dict[str, Any]] = field(default_factory=list)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    delegation_error: UpstreamDelegationError | None = None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    state = _World(runs=_Runs())
    state.release.set()

    async def delegated_user(*, grant_id: str, user_id: str, tenant: str) -> delegation.DelegatedUser:
        assert (grant_id, user_id, tenant) == (GRANT_ID, USER_ID, TENANT)
        if state.delegation_error is not None:
            raise state.delegation_error
        return delegation.DelegatedUser(principal=SimpleNamespace(user_id="delegated"), access_token="host-token")

    async def chat(*, request: BaseAgentRequest, id: str, current_user: Any, credentials: Any) -> dict[str, Any]:
        state.chat_calls.append(
            {
                "message_id": request.message_id,
                "conversation_id": request.conversation_id,
                "non_interactive": request._non_interactive_client,
                "origin_type": request.origin_type,
                "agent_id": id,
                "user": current_user.user_id,
                "bearer": credentials.credentials,
            }
        )
        await state.release.wait()
        return {"conversation_id": "conv-1", "assistant_message": "Created the account.", "run_status": "completed"}

    for name in ("start_or_reuse_run", "finish_run", "get_run"):
        monkeypatch.setattr(tools, name, getattr(state.runs, name))
    monkeypatch.setattr(delegation, "delegated_user", delegated_user)
    monkeypatch.setattr("agentflow_core.app.mcp_server.tools.delegated_user", delegated_user)
    monkeypatch.setattr("agentflow_core.app.agent_chat_execution.execute_agent_chat", chat)
    monkeypatch.setattr("agentflow_core.app.mcp_server.tools.execute_agent_chat", chat)
    return state


def _context(enabled_tools: tuple[str, ...] = ("get_prompt", "ask_agent")) -> AgentMcpRequestContext:
    return AgentMcpRequestContext(
        tenant=TENANT,
        agent_id="agent-1",
        agent=SimpleNamespace(name="Sales Agent"),
        principal=SimpleNamespace(user_id="mcp-principal"),
        is_tenant_admin=False,
        exposure=SimpleNamespace(enabled_tools=enabled_tools),
        grant_id=GRANT_ID,
        grant_user_id=USER_ID,
        client_id="client",
        resource="https://api.agentflow.test/mcp/x/agx_x",
        available_tool_names=frozenset(),
        granted_scopes=frozenset({"agentflow:read", "agentflow:run"}),
    )


def test_get_agent_run_is_listed_only_alongside_ask_agent() -> None:
    assert tools.visible_tool_names(_context(("get_prompt",))) == ("get_prompt",)
    assert tools.visible_tool_names(_context()) == ("get_prompt", "ask_agent", "get_agent_run")
    assert tools.tool_definition("ask_agent").annotations.read_only_hint is False


async def test_ask_agent_runs_one_turn_as_the_signed_in_user(world: _World) -> None:
    result = await tools.TOOL_HANDLERS["ask_agent"](_context(), {"message": "Create Acme", "conversation_id": "c-0"})

    (call,) = world.chat_calls
    # The user's own host token, never the MCP token; the run id is the chat message_id, so core dedupes retries.
    assert call["bearer"] == "host-token" and call["user"] == "delegated"
    assert call["message_id"] == result["run_id"] and call["conversation_id"] == "c-0"
    # A normal conversation (no special origin), but approval prompts are declined: the client cannot answer them.
    assert call["non_interactive"] is True and call["origin_type"] is None
    assert result["status"] == "completed" and result["answer"] == "Created the account."
    assert world.runs.finished[0]["status"] == "completed"


async def test_a_matching_finished_run_is_returned_without_running_the_agent_again(world: _World) -> None:
    world.runs.reuse = AgentMcpRun(
        id="run-0",
        grant_id=GRANT_ID,
        conversation_id="conv-1",
        status="completed",
        result={"conversation_id": "conv-1", "answer": "Created the account."},
        stale=False,
    )

    result = await tools.TOOL_HANDLERS["ask_agent"](_context(), {"message": "Create Acme"})

    assert world.chat_calls == []
    assert (result["run_id"], result["status"], result["answer"]) == ("run-0", "completed", "Created the account.")


async def test_a_slow_turn_hands_back_a_run_id_and_keeps_running(world: _World, monkeypatch) -> None:
    monkeypatch.setattr(tools, "RUN_WAIT_SECONDS", 0.05)
    world.release.clear()

    first = await tools.TOOL_HANDLERS["ask_agent"](_context(), {"message": "Long job"})
    assert first["status"] == "running" and "get_agent_run" in first["message"]

    world.release.set()
    monkeypatch.setattr(tools, "RUN_WAIT_SECONDS", 5.0)
    final = await tools.TOOL_HANDLERS["get_agent_run"](_context(), {"run_id": first["run_id"]})
    assert (final["status"], final["answer"]) == ("completed", "Created the account.")
    assert len(world.chat_calls) == 1


async def test_another_grants_live_local_run_is_unknown(world: _World, monkeypatch) -> None:
    monkeypatch.setattr(tools, "RUN_WAIT_SECONDS", 0)
    world.release.clear()
    owner = _context()
    first = await tools.TOOL_HANDLERS["ask_agent"](owner, {"message": "Create Acme"})
    run_id = first["run_id"]
    task = tools._local_runs.tasks[run_id]
    other = _context()
    object.__setattr__(other, "grant_id", "grant-2")
    try:
        # Keep the local task present: clearing it tests only the correctly scoped database path.
        monkeypatch.setattr(tools, "RUN_WAIT_SECONDS", 5)
        waiter = asyncio.create_task(tools.TOOL_HANDLERS["get_agent_run"](other, {"run_id": run_id}))
        world.release.set()
        with pytest.raises(tools.AgentMcpToolError, match="Unknown run_id"):
            await waiter
    finally:
        world.release.set()
        await task
    with pytest.raises(tools.AgentMcpToolError, match="Unknown run_id"):
        await tools.TOOL_HANDLERS["get_agent_run"](other, {"run_id": run_id})
    assert (await tools.TOOL_HANDLERS["get_agent_run"](owner, {"run_id": run_id}))["answer"] == "Created the account."


async def test_no_usable_host_session_fails_the_run_and_asks_to_reconnect(world: _World) -> None:
    world.delegation_error = UpstreamDelegationError(delegation.RECONNECT_MESSAGE, reconnect=True)

    result = await tools.TOOL_HANDLERS["ask_agent"](_context(), {"message": "Create Acme"})

    assert world.chat_calls == []
    assert (result["status"], result["reconnect"]) == ("failed", True)
    assert "Reconnect" in result["error"]


def test_no_api_request_can_make_a_turn_non_interactive() -> None:
    with pytest.raises(ValueError):
        BaseAgentRequest.model_validate({"message": "hi", "message_id": "m", "_non_interactive_client": True})
    assert BaseAgentRequest(message="hi", message_id="m")._non_interactive_client is False


# --- delegation: the user's own host token from the stored upstream session -------------------------------------------


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch, identity_provider: IdentityProvider) -> dict[str, Any]:
    state: dict[str, Any] = {"encrypted": get_encryption_service().encrypt("rt-1"), "swaps": []}
    identity_provider.response = httpx.Response(200, json={"access_token": "host-at", "refresh_token": "rt-2"})

    async def get_upstream_refresh_token(grant_id: str, *, login_issuer: str, session: Any) -> str | None:
        return state["encrypted"]

    async def replace_upstream_refresh_token(*, grant_id: str, replacement: str | None, session: Any) -> None:
        state["swaps"].append(get_encryption_service().decrypt(replacement) if replacement else None)
        state["encrypted"] = replacement

    async def resolve(config: Any, tokens: Any) -> UpstreamUser:
        assert tokens.access_token == "host-at"
        return UpstreamUser(
            principal=SimpleNamespace(user_id="p"),
            subject=state.get("subject", USER_ID),
            login_issuer=config.upstream.recorded_issuer,
            tenant=TENANT,
            email=None,
            name=None,
            permissions=(),
        )

    @asynccontextmanager
    async def write_scope(_session=None):
        yield SimpleNamespace()

    monkeypatch.setattr(delegation, "tenant_write_scope", write_scope)
    monkeypatch.setattr(delegation, "get_upstream_refresh_token", get_upstream_refresh_token)
    monkeypatch.setattr(delegation, "replace_upstream_refresh_token", replace_upstream_refresh_token)
    monkeypatch.setattr(delegation, "resolve_upstream_user", resolve)
    return state


@pytest.mark.parametrize(
    ("login_settings", "token_url", "client_id"),
    [
        pytest.param("oauth_settings", OIDC_TOKEN_URL, "oidc-client", id="oidc"),
        pytest.param("auth0_settings", f"{AUTH0_ISSUER}oauth/token", "auth0-client", id="deprecated-auth0"),
    ],
)
async def test_delegation_mints_the_users_token_and_persists_upstream_rotation(
    request: pytest.FixtureRequest,
    stored: dict[str, Any],
    identity_provider: IdentityProvider,
    login_settings: str,
    token_url: str,
    client_id: str,
) -> None:
    request.getfixturevalue(login_settings)
    user = await delegation.delegated_user(grant_id=GRANT_ID, user_id=USER_ID, tenant=TENANT)

    assert user.access_token == "host-at"
    assert identity_provider.urls == [token_url]
    assert identity_provider.form() == {
        "grant_type": "refresh_token",
        "client_id": client_id,
        "client_secret": client_id.replace("client", "secret"),
        "refresh_token": "rt-1",
    }
    assert stored["swaps"] == ["rt-2"]


async def test_a_dead_upstream_session_is_dropped_and_the_user_asked_to_reconnect(
    stored: dict[str, Any], identity_provider: IdentityProvider
) -> None:
    identity_provider.response = httpx.Response(403, json={"error": "invalid_grant"})

    with pytest.raises(UpstreamDelegationError) as exc:
        await delegation.delegated_user(grant_id=GRANT_ID, user_id=USER_ID, tenant=TENANT)

    assert exc.value.reconnect is True
    assert stored["swaps"] == [None]


async def test_an_upstream_outage_is_retryable_and_keeps_the_session(
    stored: dict[str, Any], identity_provider: IdentityProvider
) -> None:
    identity_provider.response = httpx.Response(503, text="unavailable")

    with pytest.raises(UpstreamDelegationError) as exc:
        await delegation.delegated_user(grant_id=GRANT_ID, user_id=USER_ID, tenant=TENANT)

    assert exc.value.reconnect is False
    assert stored["swaps"] == []


async def test_a_token_for_a_different_user_is_never_used(stored: dict[str, Any]) -> None:
    stored["subject"] = "auth0|someone-else"

    with pytest.raises(UpstreamDelegationError, match="Reconnect"):
        await delegation.delegated_user(grant_id=GRANT_ID, user_id=USER_ID, tenant=TENANT)


async def test_losing_lease_cancels_detached_turn_and_reports_uncertain_completion(world: _World, monkeypatch) -> None:
    world.release.clear()
    monkeypatch.setattr(tools, "RUN_HEARTBEAT_SECONDS", 0.001)

    async def lost_lease(*, run_id: str) -> bool:
        assert run_id in world.runs.rows
        return False

    monkeypatch.setattr(tools, "renew_run_lease", lost_lease)
    result = await tools.TOOL_HANDLERS["ask_agent"](_context(), {"message": "Create Acme"})
    assert len(world.chat_calls) == 1
    assert (result["status"], result["completion_uncertain"]) == ("failed", True)
    assert "answer" not in result
    assert world.runs.finished[-1]["result"]["completion_uncertain"] is True


async def test_late_result_cannot_report_success_after_lease_fence_rejects_its_write(
    world: _World, monkeypatch
) -> None:
    async def rejected_finish(**_kwargs) -> bool:
        return False

    monkeypatch.setattr(tools, "finish_run", rejected_finish)
    result = await tools.TOOL_HANDLERS["ask_agent"](_context(), {"message": "Create Acme"})
    assert (result["status"], result["completion_uncertain"]) == ("failed", True)
    assert "answer" not in result
