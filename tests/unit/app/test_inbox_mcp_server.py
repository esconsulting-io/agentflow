"""Inbox MCP wire tests. Replace only the authenticated HTTP route and decision storage."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
import json
import logging
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
from pydantic import SecretStr
import pytest

from agentflow_core.app.mcp_server import delegation
from agentflow_core.app.mcp_server.inbox import server
from agentflow_core.config.settings import settings
from agentflow_core.decision_requests import service
from agentflow_core.decision_requests.errors import DecisionConflict, DecisionInvalid
from agentflow_core.decision_requests.models import CreateDecision, Decision, DecisionPage, InboxContext
from agentflow_core.observability.enhanced_logger import EnhancedJSONFormatter
from tests.fixtures.principals import authenticated_principal_fixture


def context(tenant="north", user="pat"):
    return InboxContext(
        tenant=tenant,
        principal=authenticated_principal_fixture(user_id=user, tenant_name=tenant),
        connection_id="connection",
        client_id="client",
    )


def rendered_logs(caplog):
    formatter = EnhancedJSONFormatter()
    logs = "\n".join(formatter.format(record) for record in caplog.records)
    assert "decision_inbox.mcp.call" in logs
    return logs


@pytest.fixture(autouse=True)
def enabled(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="agent_framework")
    caplog.set_level(logging.DEBUG, logger="sse_starlette.sse")
    monkeypatch.setattr(settings, "DECISION_INBOX_ENABLED", True)
    monkeypatch.setattr(settings, "AGENT_MCP_TOKEN_SECRET", SecretStr("test-only" * 5))


@pytest.fixture
def decision():
    payload = CreateDecision(
        title="Private question",
        source="Test",
        options=[{"id": "a", "label": "A"}, {"id": "b", "label": "B"}],
        idempotency_key="retry",
    )
    return Decision(
        id=str(uuid4()),
        kind="request",
        status="pending",
        title=payload.title,
        context=None,
        questions=[payload.question()],
        recommended_option_id=None,
        source=payload.source,
        link=None,
        due_at=None,
        conversation_id=None,
        conversation_title=None,
        answers=None,
        created_at=datetime.now(UTC),
        closed_at=None,
    )


@asynccontextmanager
async def replica(identity):
    manager = server.build_inbox_mcp_session_manager()

    async def route(scope, receive, send):
        scope[server.INBOX_MCP_SCOPE_KEY] = identity
        await manager.handle_request(scope, receive, send)

    async def rpc(method, **params):
        response = await client.post(
            "/mcp/inbox",
            headers={"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"},
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/json"
        return response.json()

    async def call(name, arguments=None, *, key=None):
        metadata = {} if key is None else {"inbox": {"key": key}}
        return (await rpc("tools/call", name=name, arguments={} if arguments is None else arguments, _meta=metadata))[
            "result"
        ]

    transport = httpx.ASGITransport(app=route)
    async with manager.run(), httpx.AsyncClient(transport=transport, base_url="https://api.agentflow.test") as client:
        yield rpc, call


async def test_server_rejects_a_missing_connection_and_disabled_inbox(monkeypatch):
    async with replica(replace(context(), connection_id=None)) as (rpc, _):
        assert (await rpc("tools/list"))["error"]["code"] == -32600
    monkeypatch.setattr(settings, "DECISION_INBOX_ENABLED", False)
    async with replica(context()) as (rpc, _):
        assert (await rpc("resources/list"))["error"]["code"] == -32600


async def test_only_list_opens_the_packaged_app_and_only_the_app_can_refresh_or_answer():
    async with replica(context()) as (rpc, _):
        tools = (await rpc("tools/list"))["result"]["tools"]
        visibility = {tool["name"]: tool["_meta"]["ui"]["visibility"] for tool in tools}
        assert visibility == {
            "create_decision": ["model"],
            "get_decision": ["model"],
            "list_decisions": ["model"],
            "withdraw_decision": ["model"],
            "refresh_card": ["app"],
            "answer_decision": ["app"],
        }
        [linked] = [tool for tool in tools if "resourceUri" in tool["_meta"]["ui"]]
        assert linked["name"] == "list_decisions"
        [resource] = (await rpc("resources/list"))["result"]["resources"]
        uri = resource["uri"]
        assert (
            uri.startswith("ui://") and linked["_meta"]["ui/resourceUri"] == linked["_meta"]["ui"]["resourceUri"] == uri
        )
        [card] = (await rpc("resources/read", uri=uri))["result"]["contents"]
        assert card["mimeType"] == resource["mimeType"] == "text/html;profile=mcp-app"
        assert card["_meta"]["ui"]["csp"] == {"connectDomains": [], "resourceDomains": []}
        assert card["text"].startswith("<!doctype html>")
        assert (await rpc("resources/read", uri="ui://other"))["error"]["code"] == -32002


async def test_capabilities_cross_replicas_only_in_metadata_and_scope_to_the_exact_action(
    monkeypatch, decision, caplog
):
    owner = context()
    fresh = owner.principal.model_copy(update={"name": "Refreshed", "raw_token": "private-provider-token"})
    renewed_owner = replace(owner, principal=fresh.model_copy(update={"raw_token": None}))
    refresh = AsyncMock(return_value=delegation.DelegatedUser(principal=fresh, access_token="private-provider-token"))
    monkeypatch.setattr(delegation, "delegated_user", refresh)
    other = decision.model_copy(update={"id": str(uuid4())})
    page = DecisionPage(decisions=[decision, other], next_cursor="next")
    listing = AsyncMock(return_value=page)
    answering = AsyncMock(return_value=decision.model_copy(update={"status": "answered"}))
    monkeypatch.setattr(service, "list_decisions", listing)
    monkeypatch.setattr(service, "answer_decision", answering)
    args = {"id": decision.id, "answers": {"choice": "private reply"}}
    async with replica(owner) as (_, call):
        result = await call("list_decisions")
    listing.assert_awaited_once_with(owner, limit=5, cursor=None)
    assert result["structuredContent"] == page.model_dump(mode="json")
    keys = result.pop("_meta")["inbox"]
    key = keys["answers"][decision.id]
    assert set(keys["answers"]) == {decision.id, other.id}
    for secret in [*keys["answers"].values(), keys["refresh"]]:
        assert secret not in json.dumps(result)

    for stranger in [
        context(user="sam"),
        context(tenant="south"),
        replace(owner, connection_id="other"),
        replace(owner, client_id="other"),
    ]:
        async with replica(stranger) as (_, call):
            assert (await call("answer_decision", args, key=key))["structuredContent"] == {"code": "forbidden"}
            assert (await call("refresh_card", key=keys["refresh"]))["structuredContent"] == {"code": "forbidden"}
    async with replica(owner) as (_, call):
        for wrong in [None, "forged", keys["refresh"], keys["answers"][other.id]]:
            assert (await call("answer_decision", args, key=wrong))["structuredContent"] == {"code": "forbidden"}
        assert (await call("refresh_card", key=key))["structuredContent"] == {"code": "forbidden"}
        assert (await call("answer_decision", {**args, "key": key}))["isError"] is True
        answering.assert_not_awaited()
        listing.assert_awaited_once()
        refreshed = await call("refresh_card", {"cursor": "next"}, key=keys["refresh"])
        listing.assert_awaited_with(owner, limit=5, cursor="next")
        assert refreshed["structuredContent"] == page.model_dump(mode="json")
        renewed = refreshed.pop("_meta")["inbox"]
        assert renewed["answers"][decision.id] not in json.dumps(refreshed)
        assert renewed["refresh"] not in json.dumps(refreshed)
        refresh.assert_not_awaited()
        reply = await call("answer_decision", args, key=key)
        refresh.assert_awaited_once_with(
            grant_id=owner.connection_id, user_id=owner.principal.identity.subject, tenant=owner.tenant
        )
        answering.assert_awaited_once_with(renewed_owner, decision.id, args["answers"])
        assert reply["structuredContent"]["status"] == "answered"
        assert key not in json.dumps(reply)
        answering.side_effect = DecisionConflict
        assert (await call("answer_decision", {"id": decision.id}, key=key))["structuredContent"] == {"code": "closed"}
        answering.assert_awaited_with(renewed_owner, decision.id, {})
        listing.side_effect = DecisionInvalid
        stale = await call("refresh_card", {"cursor": "old"}, key=keys["refresh"])
        assert stale["structuredContent"] == {"code": "invalid_cursor"}
    logs = rendered_logs(caplog)
    for secret in [key, keys["refresh"], decision.title, "private reply"]:
        assert secret not in logs


async def test_expired_card_cannot_read_or_write(monkeypatch, decision):
    listing = AsyncMock(return_value=DecisionPage(decisions=[decision], next_cursor=None))
    answering = AsyncMock()
    monkeypatch.setattr(service, "list_decisions", listing)
    monkeypatch.setattr(service, "answer_decision", answering)
    async with replica(context()) as (_, call):
        keys = (await call("list_decisions"))["_meta"]["inbox"]
        monkeypatch.setattr(server, "time", lambda: 4_000_000_000)
        assert (await call("refresh_card", key=keys["refresh"]))["structuredContent"] == {"code": "forbidden"}
        result = await call("answer_decision", {"id": decision.id}, key=keys["answers"][decision.id])
        assert result["structuredContent"] == {"code": "forbidden"}
    listing.assert_awaited_once()
    answering.assert_not_awaited()


async def test_external_request_round_trip_and_safe_errors(monkeypatch, decision, caplog):
    owner = context()
    create = AsyncMock(return_value=(decision, True))
    read = AsyncMock(return_value=decision)
    withdraw = AsyncMock(return_value=decision.model_copy(update={"status": "withdrawn"}))
    monkeypatch.setattr(service, "create_decision", create)
    monkeypatch.setattr(service, "get_decision", read)
    monkeypatch.setattr(service, "withdraw_decision", withdraw)
    payload = {
        "title": decision.title,
        "source": decision.source,
        "idempotency_key": "try-1",
        "options": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}],
    }
    async with replica(owner) as (_, call):
        invalid = await call("create_decision", {**payload, "user_id": "somebody else"})
        assert invalid["structuredContent"] == {"code": "invalid"}
        assert decision.title not in json.dumps(invalid)
        create.assert_not_awaited()
        created = await call("create_decision", payload)
        assert created["structuredContent"]["id"] == decision.id
        create.assert_awaited_once_with(owner, CreateDecision.model_validate(payload))
        malformed = await call("get_decision", {"id": "before\x00after"})
        assert malformed["structuredContent"] == {"code": "invalid"}
        read.assert_not_awaited()
        found = await call("get_decision", {"id": decision.id})
        assert found["structuredContent"] == decision.model_dump(mode="json")
        read.assert_awaited_once_with(owner, decision.id)
        removed = await call("withdraw_decision", {"id": decision.id})
        assert removed["structuredContent"]["status"] == "withdrawn"
        withdraw.assert_awaited_once_with(owner, decision.id)
        assert all("_meta" not in result for result in (created, found, removed))
        read.side_effect = RuntimeError(decision.title)
        failure = await call("get_decision", {"id": decision.id})
        assert failure["isError"] is True and failure["structuredContent"] == {"code": "failed"}
        assert decision.title not in json.dumps(failure) + rendered_logs(caplog)
