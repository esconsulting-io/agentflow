"""Live journey: the parent uses ``message_agent`` with send_and_wait and gets its child's reply.

Requires a running AgentFlow API with a real LLM, ``WORKER_MODE=both`` and ``INTERNAL_API_TOKEN``. The server is
``AGENTFLOW_E2E_BASE_URL`` (default ``http://localhost:8000``). Requests authenticate with
``AGENTFLOW_E2E_BEARER_TOKEN`` when set; otherwise the server must run with ``DEV_AUTH_BYPASS=true``.

The child is blocked in its parent-recipient send_and_wait when the parent's message arrives, so it consumes the
message inline and keeps writing. Its answer reaches the parent's wait only if it is written after the parent's
message in conversation order.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any
import uuid

import httpx
import pytest

pytestmark = [pytest.mark.e2e, pytest.mark.real_api, pytest.mark.live]

_BASE_URL = os.environ.get("AGENTFLOW_E2E_BASE_URL", "http://localhost:8000").rstrip("/")
_BEARER_TOKEN = os.environ.get("AGENTFLOW_E2E_BEARER_TOKEN")
_TURN_TIMEOUT_SECONDS = 240.0
_SETTLE_TIMEOUT_SECONDS = 300.0

_PROMPT = (
    "Start DefaultSubAgent as a background task (blocking=false) with exactly this task: "
    "'Do not research anything. Call message_agent with recipient={type: parent}, mode send_and_wait and the message "
    '"Which color should I use?". When the parent answers, reply with exactly: done: <the color>.\' '
    "Then stop and wait. When the sub-agent asks you which color to use, answer it with "
    "message_agent with recipient={type: task, task_id: the delegated task ID}, "
    "mode send_and_wait and the message 'blue'."
)


def _headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if _BEARER_TOKEN:
        headers["Authorization"] = f"Bearer {_BEARER_TOKEN}"
    return headers


def _json_object(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


async def _main_agent_id(client: httpx.AsyncClient) -> str:
    response = await client.get(f"{_BASE_URL}/api/v1/agents", headers=_headers())
    assert response.status_code == 200, response.text[:500]
    payload = response.json()
    agents = payload if isinstance(payload, list) else payload.get("agents", payload.get("data"))
    matches = [agent for agent in agents if agent.get("name") == "MainAgent"]
    assert len(matches) == 1
    return str(matches[0]["id"])


async def _start_conversation(client: httpx.AsyncClient, message: str) -> str:
    """Stream one MainAgent turn to its successful root END and return the conversation id."""
    agent_id = await _main_agent_id(client)
    body = {"message": message, "message_id": f"e2e_msg_{uuid.uuid4().hex[:12]}", "stream": True}
    conversation_id: str | None = None
    root_succeeded = False
    async with client.stream("POST", f"{_BASE_URL}/api/v1/agents/{agent_id}/chat", json=body, headers=_headers()) as r:
        assert r.status_code == 200, (await r.aread()).decode()[:500]
        async for line in r.aiter_lines():
            if not line.startswith("data: "):
                continue
            event = json.loads(line[6:])
            if event.get("type") == "stream_accepted":
                conversation_id = event["content"]["conversation_id"]
            elif event.get("type") == "end" and event.get("parent_call_id") is None:
                root_succeeded = True
    assert root_succeeded, "MainAgent turn did not reach a root END event"
    assert conversation_id is not None
    return conversation_id


async def _tool_results(client: httpx.AsyncClient, conversation_id: str, tool_name: str) -> list[dict[str, Any]]:
    """Every completed call of ``tool_name`` in the persisted timeline, as ``{"input", "result"}``."""
    timeline = await client.get(f"{_BASE_URL}/api/v1/conversations/{conversation_id}/timeline", headers=_headers())
    assert timeline.status_code == 200, timeline.text[:500]
    starts: dict[str, Any] = {}
    calls: dict[str, dict[str, Any]] = {}
    for message in timeline.json()["messages"]:
        for event in message.get("unifiedEvents", []):
            if event.get("call_name") == tool_name and event["type"] == "start":
                starts[event["call_id"]] = _json_object(event["content"]["input"])
            elif event["type"] == "end" and event["call_id"] in starts:
                calls[event["call_id"]] = {
                    "input": starts[event["call_id"]],
                    "result": _json_object(event["content"]["result"]),
                }
    return list(calls.values())


async def test_parent_send_and_wait_receives_the_reply_of_a_waiting_child() -> None:
    """Fails when the child's answer to an inline-consumed parent message is invisible to the parent's wait."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(_TURN_TIMEOUT_SECONDS, connect=10.0)) as client:
        try:
            conversation_id = await _start_conversation(client, _PROMPT)
        except httpx.ConnectError:
            pytest.fail(f"Agent messaging E2E requires a running AgentFlow API at {_BASE_URL}")

        loop = asyncio.get_running_loop()
        deadline = loop.time() + _SETTLE_TIMEOUT_SECONDS
        waits: list[dict[str, Any]] = []
        while not waits:
            assert loop.time() < deadline, "the parent never answered the child with message_agent(send_and_wait)"
            await asyncio.sleep(3)
            waits = [
                call
                for call in await _tool_results(client, conversation_id, "message_agent")
                if call["input"]["recipient"]["type"] == "task" and call["input"].get("mode") == "send_and_wait"
            ]

    (wait,) = waits
    assert wait["input"]["message"].strip().lower().startswith("blue")
    reply = wait["result"]["reply"]
    assert reply is not None, wait["result"]
    assert "done: blue" in reply["content"].lower()
