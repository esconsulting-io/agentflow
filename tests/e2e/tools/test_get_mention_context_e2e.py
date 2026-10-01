"""Live MainAgent journeys for ``@``-mentioned knowledge bases and files.

Requires a running AgentFlow API with a real LLM and a tenant the test may write to. The server is
``AGENTFLOW_E2E_BASE_URL`` (default ``http://localhost:8000``). Requests authenticate with
``AGENTFLOW_E2E_BEARER_TOKEN`` when set; otherwise the server must run with ``DEV_AUTH_BYPASS=true`` and a tenant-admin
dev principal (the KB journey attaches a KB to MainAgent). Each test creates and deletes its own KB or attachment
through the public API. Assertions are structural: which tools ran, with which arguments, and whether the answer
carries the seeded fact.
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
    turn = ChatTurn()
    body: dict[str, Any] = {"message": message, "message_id": f"e2e_msg_{uuid.uuid4().hex[:12]}", "stream": True}
    if conversation_id is not None:
        body["conversation_id"] = conversation_id
    async with client.stream("POST", f"/api/v1/agent/{agent_id}/chat", json=body, headers=_headers()) as response:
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
                call = ToolCall(name=event["call_name"], arguments=_json_object(event["content"].get("input")) or {})
                calls_by_id[call_id] = call
                turn.tool_calls.append(call)
            elif event["type"] == "end" and call_id in calls_by_id:
                calls_by_id[call_id].result = _json_object(event["content"])
                calls_by_id[call_id].succeeded = True
    return turn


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


async def test_knowledge_base_mention_resolves_and_the_answer_uses_its_content() -> None:
    """Fails when MainAgent cannot resolve an @-mentioned KB with get_mention_context or does not answer from it."""
    name = f"Quillmoor Relay Handbook {uuid.uuid4().hex[:6]}"
    text = (
        "# Quillmoor Relay Handbook\n\n## Warranty\n\n"
        "Every Quillmoor relay carries a 41-month limited warranty from the date of installation.\n"
    )
    async with _client() as client:
        agent_id = await _main_agent_id(client)
        kb_id = await _create_knowledge_base(client, name=name, text=text)
        try:
            attached = await client.post(f"/api/v1/agents/{agent_id}/knowledge-bases/{kb_id}", headers=_headers())
            assert attached.status_code == 200, attached.text[:500]

            turn = await _chat(
                client,
                agent_id,
                f'How long is the warranty on a Quillmoor relay, according to <mention type="knowledge_base" '
                f'id="{kb_id}" />?',
            )
        finally:
            await client.delete(f"/api/v1/knowledge-bases/{kb_id}", headers=_headers())

    lookups = [call for call in turn.calls("get_mention_context") if call.arguments.get("mention_id") == kb_id]
    assert lookups, [call.name for call in turn.tool_calls]
    assert all(call.succeeded for call in lookups)
    assert lookups[0].arguments == {"mention_type": "knowledge_base", "mention_id": kb_id}
    assert "searchable_by_you: true" in json.dumps(lookups[0].result)
    assert "41" in turn.answer


async def test_file_mention_is_read_with_the_file_reader_not_knowledge_base_retrieval() -> None:
    """Fails when MainAgent searches knowledge bases for an @-mentioned file instead of reading the file."""
    async with _client() as client:
        agent_id = await _main_agent_id(client)
        created = await client.post("/api/v1/conversations", json={"agent_id": agent_id}, headers=_headers())
        assert created.status_code == 200, created.text[:500]
        conversation_id = created.json()["conversation"]["id"]
        uploaded = await client.post(
            f"/api/v1/agents/{agent_id}/attachments",
            headers=_headers(json_body=False),
            data={"conversation_id": conversation_id},
            files={
                "file": (
                    "bramblewick-orchard.md",
                    b"# Bramblewick Orchard\n\nThe Bramblewick orchard ships 1,284 crates of pears every Thursday.\n",
                    "text/markdown",
                )
            },
        )
        assert uploaded.status_code == 200, uploaded.text[:500]
        file_id = uploaded.json()["file_id"]

        turn = await _chat(
            client,
            agent_id,
            f'How many crates does the orchard ship each week, according to <mention type="file" id="{file_id}" />?',
            conversation_id=conversation_id,
        )

    assert turn.calls("retrieval") == []
    file_lookups = [
        call
        for call in [*turn.calls("read_file"), *turn.calls("get_mention_context")]
        if file_id in json.dumps(call.arguments)
    ]
    assert file_lookups, [call.name for call in turn.tool_calls]
    assert any(call.name == "read_file" and call.succeeded for call in file_lookups)
    assert "1,284" in turn.answer or "1284" in turn.answer
