"""Live MainAgent journeys where only ``get_mention_context`` can say what a ``<mention>`` refers to.

Each prompt carries a bare ``<mention type id />`` tag in the message text, with no ``context_refs``, so nothing is
resolved inbound and the agent holds only a type and an id. Every fact the answer is checked for exists only in the
mentioned entity's identity: a KB that is readable but not assigned to MainAgent (so ``retrieval`` cannot reach it),
a file's name, and a tenant-configured mention type's fields.

Requires a running AgentFlow API with a real LLM and a tenant the test may write to. The server is
``AGENTFLOW_E2E_BASE_URL`` (default ``http://localhost:8000``). Requests authenticate with
``AGENTFLOW_E2E_BEARER_TOKEN`` when set; otherwise the server must run with ``DEV_AUTH_BYPASS=true`` and a tenant-admin
dev principal (the ticket journey creates a mention type). Each test creates and deletes its own KB, attachment or
mention type through the public API. Assertions are structural: which tools ran, with which arguments, whether they
succeeded, and whether the answer carries a fact only the mention lookup returned.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import os
import time
from typing import Any
import uuid

import httpx
import pytest

pytestmark = [pytest.mark.e2e, pytest.mark.real_api, pytest.mark.live]

_BASE_URL = os.environ.get("AGENTFLOW_E2E_BASE_URL", "http://localhost:8000").rstrip("/")
_BEARER_TOKEN = os.environ.get("AGENTFLOW_E2E_BEARER_TOKEN")
_TURN_TIMEOUT_SECONDS = 240.0
_KB_READY_TIMEOUT_SECONDS = 300.0


@dataclass
class ToolCall:
    name: str
    arguments: dict[str, Any]
    result: Any = None
    succeeded: bool = False


@dataclass
class ChatTurn:
    answer: str = ""
    root_succeeded: bool = False
    tool_calls: list[ToolCall] = field(default_factory=list)

    def calls(self, name: str) -> list[ToolCall]:
        return [call for call in self.tool_calls if call.name == name]


def _headers(*, json_body: bool = True) -> dict[str, str]:
    headers = {"Content-Type": "application/json"} if json_body else {}
    if _BEARER_TOKEN:
        headers["Authorization"] = f"Bearer {_BEARER_TOKEN}"
    return headers


def _json_object(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=_BASE_URL, timeout=httpx.Timeout(_TURN_TIMEOUT_SECONDS, connect=10.0))


async def _main_agent_id(client: httpx.AsyncClient) -> str:
    try:
        response = await client.get("/api/v1/agents", headers=_headers())
    except httpx.ConnectError:
        pytest.fail(f"get_mention_context E2E requires a running AgentFlow API at {_BASE_URL}")
    assert response.status_code == 200, response.text[:500]
    payload = response.json()
    agents = payload if isinstance(payload, list) else payload.get("agents", payload.get("data"))
    matches = [agent for agent in agents if agent.get("name") == "MainAgent"]
    assert len(matches) == 1
    return str(matches[0]["id"])


async def _chat(
    client: httpx.AsyncClient, agent_id: str, message: str, *, conversation_id: str | None = None
) -> ChatTurn:
    """Stream one MainAgent turn, then read its child calls from the persisted conversation timeline."""
    owns_conversation = conversation_id is None
    try:
        turn = ChatTurn()
        body: dict[str, Any] = {"message": message, "message_id": f"e2e_msg_{uuid.uuid4().hex[:12]}", "stream": True}
        if conversation_id is not None:
            body["conversation_id"] = conversation_id
        async with client.stream("POST", f"/api/v1/agents/{agent_id}/chat", json=body, headers=_headers()) as response:
            assert response.status_code == 200, (await response.aread()).decode()[:500]
            async for line in response.aiter_lines():
                if not line.startswith("data: "):
                    continue
                event = json.loads(line[6:])
                content = event.get("content")
                if event.get("type") == "stream_accepted":
                    conversation_id = content["conversation_id"]
                elif (
                    event.get("type") == "end"
                    and event.get("parent_call_id") is None
                    and isinstance(content, dict)
                    and isinstance(content.get("result"), str)
                ):
                    turn.answer = content["result"]
                    turn.root_succeeded = True
        assert turn.root_succeeded, "MainAgent turn did not reach a successful root END event"
        assert conversation_id is not None
        timeline = await client.get(f"/api/v1/conversations/{conversation_id}/timeline", headers=_headers())
        assert timeline.status_code == 200, timeline.text[:500]

        calls_by_id: dict[str, ToolCall] = {}
        for timeline_message in timeline.json()["messages"]:
            for event in timeline_message.get("unifiedEvents", []):
                call_id = event["call_id"]
                if event.get("parent_call_id") is None:
                    continue
                if event["type"] == "start" and event.get("call_type") == "tool":
                    call = ToolCall(
                        name=event["call_name"], arguments=_json_object(event["content"].get("input")) or {}
                    )
                    calls_by_id[call_id] = call
                    turn.tool_calls.append(call)
                elif event["type"] == "end" and call_id in calls_by_id:
                    calls_by_id[call_id].result = _json_object(event["content"])
                    calls_by_id[call_id].succeeded = True
        return turn
    finally:
        if owns_conversation and conversation_id is not None:
            deleted = await client.delete(f"/api/v1/conversations/{conversation_id}", headers=_headers())
            assert deleted.status_code == 204, deleted.text[:500]


async def _create_knowledge_base(client: httpx.AsyncClient, *, name: str, text: str) -> str:
    response = await client.post(
        "/api/v1/knowledge-bases",
        headers=_headers(json_body=False),
        files={"files": ("handbook.md", text.encode(), "text/markdown")},
        data={"name": name, "description": f"{name} for the get_mention_context E2E", "enable_llm_enrichment": "false"},
    )
    assert response.status_code in {201, 202}, response.text[:500]
    if response.status_code == 201:
        return response.json()["id"]
    operation_id = response.json()["id"]
    deadline = time.monotonic() + _KB_READY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        operation = await client.get(f"/api/v1/knowledge-base-operations/{operation_id}", headers=_headers())
        assert operation.status_code == 200, operation.text[:500]
        payload = operation.json()
        if payload["status"] == "ready":
            return payload["knowledge_base_id"]
        assert payload["status"] not in {"failed_clean", "escalated", "expired"}, payload
        await asyncio.sleep(2)
    pytest.fail(f"Knowledge base creation operation {operation_id} did not become ready")


def _lookups(turn: ChatTurn, mention_type: str, mention_id: str) -> list[ToolCall]:
    lookups = [call for call in turn.calls("get_mention_context") if call.arguments.get("mention_id") == mention_id]
    assert lookups, ([call.name for call in turn.tool_calls], turn.answer[:600])
    assert all(call.succeeded for call in lookups), [call.result for call in lookups]
    assert lookups[0].arguments == {"mention_type": mention_type, "mention_id": mention_id}
    return lookups


async def test_unassigned_knowledge_base_mention_is_resolved_and_reported_as_not_searchable() -> None:
    """Fails when MainAgent does not resolve a KB it is not assigned with get_mention_context, or answers as if it
    had read a KB it cannot search."""
    marker = uuid.uuid4().hex[:6]
    name = f"Quillmoor Relay Handbook {marker}"
    text = (
        "# Quillmoor Relay Handbook\n\n## Warranty\n\n"
        "Every Quillmoor relay carries a 41-month limited warranty from the date of installation.\n"
    )
    async with _client() as client:
        agent_id = await _main_agent_id(client)
        kb_id = await _create_knowledge_base(client, name=name, text=text)
        try:
            detached = await client.delete(f"/api/v1/agents/{agent_id}/knowledge-bases/{kb_id}", headers=_headers())
            assert detached.status_code == 200, detached.text[:500]
            turn = await _chat(
                client,
                agent_id,
                f'What does <mention type="knowledge_base" id="{kb_id}" /> say about relay warranties? '
                "Name the knowledge base in your answer.",
            )
        finally:
            await client.delete(f"/api/v1/knowledge-bases/{kb_id}", headers=_headers())

    [lookup, *_] = _lookups(turn, "knowledge_base", kb_id)
    assert "searchable_by_you: false" in json.dumps(lookup.result)
    assert "Quillmoor" in turn.answer
    assert "41" not in turn.answer


async def test_file_mention_is_identified_by_the_mention_lookup() -> None:
    """Fails when MainAgent cannot say which file a bare file mention names without get_mention_context."""
    stem = f"bramblewick-ledger-{uuid.uuid4().hex[:6]}"
    async with _client() as client:
        agent_id = await _main_agent_id(client)
        upload_conversation = await client.post(
            "/api/v1/conversations", json={"agent_id": agent_id}, headers=_headers()
        )
        assert upload_conversation.status_code == 200, upload_conversation.text[:500]
        upload_conversation_id = upload_conversation.json()["conversation"]["id"]
        try:
            uploaded = await client.post(
                f"/api/v1/agents/{agent_id}/attachments",
                headers=_headers(json_body=False),
                data={"conversation_id": upload_conversation_id},
                files={
                    "file": (
                        f"{stem}.md",
                        b"# Bramblewick Orchard\n\n"
                        b"The Bramblewick orchard ships 1,284 crates of pears every Thursday.\n",
                        "text/markdown",
                    )
                },
            )
            assert uploaded.status_code == 200, uploaded.text[:500]
            file_id = uploaded.json()["file_id"]

            turn = await _chat(
                client,
                agent_id,
                f'What is the file name of <mention type="file" id="{file_id}" />, and when was it uploaded? '
                "I only need those details, not its contents.",
            )
        finally:
            deleted = await client.delete(f"/api/v1/conversations/{upload_conversation_id}", headers=_headers())
            assert deleted.status_code == 204, deleted.text[:500]

    [lookup, *_] = _lookups(turn, "file", file_id)
    assert f"{stem}.md" in json.dumps(lookup.result)
    assert stem in turn.answer


async def test_tenant_configured_mention_is_resolved_and_its_fields_answer_the_question() -> None:
    """Fails when MainAgent does not resolve a tenant-configured mention it holds only by type and id, or does not
    answer from the fields the lookup returned."""
    marker = uuid.uuid4().hex[:6]
    mention_type = f"e2e_ticket_{marker}"
    ticket_id = f"SUP-{marker}"
    async with _client() as client:
        agent_id = await _main_agent_id(client)
        created = await client.post(
            "/api/v1/mention-types",
            headers=_headers(),
            json={
                "key": mention_type,
                "label": "Support ticket",
                "description": "Customer support tickets",
                "provider_key": "static",
                "source_config": {
                    "options": [
                        {
                            "id": ticket_id,
                            "name": "Billing outage",
                            "subtitle": "P1",
                            "escalated_to": "Lanternwright team",
                        }
                    ]
                },
            },
        )
        assert created.status_code in {200, 201}, created.text[:500]
        try:
            turn = await _chat(
                client,
                agent_id,
                f'A teammate flagged <mention type="{mention_type}" id="{ticket_id}" />. '
                "Which team was it escalated to?",
            )
        finally:
            await client.delete(f"/api/v1/mention-types/{mention_type}", headers=_headers())

    [lookup, *_] = _lookups(turn, mention_type, ticket_id)
    assert "Lanternwright" in json.dumps(lookup.result)
    assert "Lanternwright" in turn.answer
