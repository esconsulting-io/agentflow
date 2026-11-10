"""Live: same-named background children dispatched in separate turns each answer their own task.

Turn one has MainAgent start a long ResearchAgent task in the background. While it still runs, turn two starts a
second, unrelated ResearchAgent task in the background. Neither child may see the other's delegated task, so each
final answer is about its own subject only.

Requires a running AgentFlow API with a real LLM and background workers (``WORKER_MODE=both``). The server is
``AGENTFLOW_E2E_BASE_URL`` (default ``http://localhost:8000``). Requests authenticate with
``AGENTFLOW_E2E_BEARER_TOKEN`` when set; otherwise the server must run with ``DEV_AUTH_BYPASS=true``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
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
_CHILDREN_TIMEOUT_SECONDS = 420.0

_TASK_A = (
    "Write a detailed briefing of at least 900 words on the quarterly filing of the fictional company BLUEFIN "
    "Corp, covering revenue, margins, risks and outlook in separate sections. Do not use any tools. End with the "
    "line 'A-DONE'."
)
_TASK_B = (
    "Invent the names of three board members of the fictional company REDWOOD Ltd. Do not use any tools. Answer "
    "in one short line that starts with 'REDWOOD board:' and ends with 'B-DONE'."
)
_DISPATCH_PROMPT = (
    "I'm QA-testing background delegation on this local dev build. Start one background task now with the "
    "ResearchAgent tool specifically (not DefaultSubAgent), blocking=false, passing this task message unchanged:\n"
    "{task}\nThen just reply 'dispatched'. If a background task finishes or checks in, do not call any tools; "
    "simply respond 'noted'."
)


@dataclass
class SubAgentCall:
    call_id: str
    task: str
    result: str | None = None


def _headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if _BEARER_TOKEN:
        headers["Authorization"] = f"Bearer {_BEARER_TOKEN}"
    return headers


def _json_object(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


async def _main_agent_id(client: httpx.AsyncClient) -> str:
    try:
        response = await client.get(f"{_BASE_URL}/api/v1/agents", headers=_headers())
    except httpx.ConnectError:
        pytest.fail(f"background sibling E2E requires a running AgentFlow API at {_BASE_URL}")
    assert response.status_code == 200, response.text[:500]
    payload = response.json()
    agents = payload if isinstance(payload, list) else payload.get("agents", payload.get("data"))
    matches = [agent for agent in agents if agent.get("name") == "MainAgent"]
    assert len(matches) == 1
    return str(matches[0]["id"])


async def _chat(client: httpx.AsyncClient, agent_id: str, message: str, conversation_id: str | None) -> str:
    """Stream one MainAgent turn to its successful root END and return the conversation id."""
    body: dict[str, Any] = {"message": message, "message_id": f"e2e_msg_{uuid.uuid4().hex[:12]}", "stream": True}
    if conversation_id is not None:
        body["conversation_id"] = conversation_id
    root_succeeded = False
    async with client.stream("POST", f"{_BASE_URL}/api/v1/agents/{agent_id}/chat", json=body, headers=_headers()) as r:
        assert r.status_code == 200, (await r.aread()).decode()[:500]
        async for line in r.aiter_lines():
            if not line.startswith("data: "):
                continue
            event = json.loads(line[6:])
            content = event.get("content")
            if event.get("type") == "stream_accepted":
                conversation_id = content["conversation_id"]
            elif event.get("type") == "end" and event.get("parent_call_id") is None and isinstance(content, dict):
                root_succeeded = isinstance(content.get("result"), str)
    assert root_succeeded, "MainAgent turn did not reach a successful root END event"
    assert conversation_id is not None
    return conversation_id


async def _research_calls(client: httpx.AsyncClient, conversation_id: str) -> dict[str, SubAgentCall]:
    """Read every ResearchAgent call, its delegated task and its final result from the persisted timeline."""
    response = await client.get(f"{_BASE_URL}/api/v1/conversations/{conversation_id}/timeline", headers=_headers())
    assert response.status_code == 200, response.text[:500]
    calls: dict[str, SubAgentCall] = {}
    for timeline_message in response.json()["messages"]:
        for event in timeline_message.get("unifiedEvents", []):
            if event.get("call_name") != "ResearchAgent" and event["call_id"] not in calls:
                continue
            content = event.get("content")
            if event["type"] == "start":
                arguments = _json_object(content.get("input")) if isinstance(content, dict) else None
                task = arguments.get("message") if isinstance(arguments, dict) else None
                calls.setdefault(event["call_id"], SubAgentCall(call_id=event["call_id"], task=str(task)))
            elif event["type"] == "end" and event["call_id"] in calls:
                result = _json_object(content)
                if isinstance(result, dict):
                    result = result.get("result", result)
                calls[event["call_id"]].result = result if isinstance(result, str) else json.dumps(result)
    return calls


def _call_for(calls: dict[str, SubAgentCall], marker: str) -> SubAgentCall:
    matches = [call for call in calls.values() if marker in call.task]
    assert len(matches) == 1, f"expected one ResearchAgent call for {marker}, got {calls}"
    return matches[0]


async def test_background_siblings_dispatched_in_separate_turns_answer_their_own_tasks() -> None:
    """Fails when a background child dispatched while a same-named sibling runs inherits the sibling's task."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(_TURN_TIMEOUT_SECONDS, connect=10.0)) as client:
        agent_id = await _main_agent_id(client)
        conversation_id = await _chat(client, agent_id, _DISPATCH_PROMPT.format(task=_TASK_A), None)
        conversation_id = await _chat(client, agent_id, _DISPATCH_PROMPT.format(task=_TASK_B), conversation_id)

        calls = await _research_calls(client, conversation_id)
        call_a = _call_for(calls, "BLUEFIN")
        call_b = _call_for(calls, "REDWOOD")
        assert call_a.result is None, "child A finished before turn two dispatched its sibling; scenario not exercised"

        deadline = time.monotonic() + _CHILDREN_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            calls = await _research_calls(client, conversation_id)
            if all(call.result is not None for call in calls.values()):
                break
            await asyncio.sleep(3)
        call_a = calls[call_a.call_id]
        call_b = calls[call_b.call_id]
        assert call_a.result is not None and call_b.result is not None, calls

        assert "BLUEFIN" in call_a.result and "A-DONE" in call_a.result, call_a.result
        assert "REDWOOD" not in call_a.result, call_a.result
        assert "REDWOOD" in call_b.result and "B-DONE" in call_b.result, call_b.result
        assert "BLUEFIN" not in call_b.result and "A-DONE" not in call_b.result, call_b.result
