"""Live MainAgent journeys that must choose ``save_memory`` (or ``write_wiki`` instead) and use a saved core memory.

Requires a running AgentFlow API with a real LLM and embeddings. The server is ``AGENTFLOW_E2E_BASE_URL`` (default
``http://localhost:8000``). Requests authenticate with ``AGENTFLOW_E2E_BEARER_TOKEN`` when set; otherwise the server
must run with ``DEV_AUTH_BYPASS=true``. The caller must have memory enabled (the default). Assertions are structural:
which tools ran, their validated arguments and results, the stored memory row, and facts carried into the answer.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import html
import json
import os
import re
from typing import Any
import uuid

import httpx
import pytest

from agentflow_core.bundled.tools.memory.memory_tools import save_memory

pytestmark = [pytest.mark.e2e, pytest.mark.real_api, pytest.mark.live]

_BASE_URL = os.environ.get("AGENTFLOW_E2E_BASE_URL", "http://localhost:8000").rstrip("/")
_BEARER_TOKEN = os.environ.get("AGENTFLOW_E2E_BEARER_TOKEN")
_TURN_TIMEOUT_SECONDS = 300.0
_CALL_TYPES = {"tool", "sub_tool", "agent", "sub_agent"}
_SAVE_RESULT_RE = re.compile(
    r"Memory (?:saved|already saved|updated)\. id=([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
)
_FISCAL_YEAR_REQUEST = "Please remember that our fiscal year starts in February."


@dataclass
class Call:
    call_id: str
    parent_call_id: str
    name: str
    arguments: dict[str, Any]
    result: Any = None
    succeeded: bool = False


@dataclass
class ChatTurn:
    answer: str = ""
    root_succeeded: bool = False
    calls: list[Call] = field(default_factory=list)

    def named(self, name: str) -> list[Call]:
        return [call for call in self.calls if call.name == name]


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


async def _chat(message: str) -> ChatTurn:
    """Stream one MainAgent turn in a new conversation, then read its tool calls from the persisted timeline.

    The live chat stream carries only root-level start/end events; tool starts, inputs, and results are persisted
    and served by ``GET /api/v1/conversations/{id}/timeline`` as ``unifiedEvents``.
    """
    turn = ChatTurn()
    conversation_id: str | None = None
    async with httpx.AsyncClient(timeout=httpx.Timeout(_TURN_TIMEOUT_SECONDS, connect=10.0)) as client:
        try:
            agent_id = await _main_agent_id(client)
        except httpx.ConnectError:
            pytest.fail(f"save_memory E2E requires a running AgentFlow API at {_BASE_URL}")
        body = {"message": message, "message_id": f"e2e_msg_{uuid.uuid4().hex[:12]}", "stream": True}
        async with client.stream(
            "POST", f"{_BASE_URL}/api/v1/agents/{agent_id}/chat", json=body, headers=_headers()
        ) as response:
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
        timeline = await client.get(f"{_BASE_URL}/api/v1/conversations/{conversation_id}/timeline", headers=_headers())
        assert timeline.status_code == 200, timeline.text[:500]

    calls_by_id: dict[str, Call] = {}
    for timeline_message in timeline.json()["messages"]:
        for event in timeline_message.get("unifiedEvents", []):
            call_id = event["call_id"]
            parent_call_id = event.get("parent_call_id")
            if parent_call_id is None:
                continue
            if event["type"] == "start" and event.get("call_type") in _CALL_TYPES:
                call = Call(
                    call_id=call_id,
                    parent_call_id=parent_call_id,
                    name=event["call_name"],
                    arguments=_json_object(event["content"].get("input")) or {},
                )
                calls_by_id[call_id] = call
                turn.calls.append(call)
            elif event["type"] == "end" and call_id in calls_by_id:
                calls_by_id[call_id].result = _json_object(event["content"])
                calls_by_id[call_id].succeeded = True
    return turn


def _saved_memory_id(call: Call) -> str:
    result = call.result.get("result") if isinstance(call.result, dict) else call.result
    assert isinstance(result, str), call.result
    match = _SAVE_RESULT_RE.fullmatch(result.split(" previous=", 1)[0])
    assert match is not None, result
    return match.group(1)


async def _stored_memory(memory_id: str) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.get(f"{_BASE_URL}/api/v1/memories/{memory_id}", headers=_headers())
    assert response.status_code == 200, response.text[:500]
    return response.json()


async def test_remember_request_saves_exactly_one_memory() -> None:
    """Fails when MainAgent does not call save_memory exactly once for an explicit remember request, sends invalid
    arguments, or reports an id with no stored memory holding the fact."""
    turn = await _chat(_FISCAL_YEAR_REQUEST)

    [call] = turn.named("save_memory")
    save_memory.get().args_schema.model_validate(call.arguments)
    assert call.succeeded
    stored = await _stored_memory(_saved_memory_id(call))
    assert "february" in stored["content"].lower()


async def test_reference_procedure_goes_to_the_wiki_not_memory() -> None:
    """Fails when a multi-step procedure the user wants as a reference page is stored as a memory row instead of a
    wiki page."""
    turn = await _chat(
        "Write up our release checklist as a reference page: 1) freeze main 2) tag 3) deploy staging 4) smoke "
        "5) deploy prod."
    )

    assert turn.named("save_memory") == []
    writes = turn.named("write_wiki")
    assert writes
    assert any(write.succeeded for write in writes)


async def test_core_fact_saved_in_one_conversation_is_used_in_the_next() -> None:
    """Fails when a core memory saved in one conversation is not available to MainAgent in a new conversation."""
    nickname = "Tavi" + "".join(chr(ord("a") + int(digit, 16) % 26) for digit in uuid.uuid4().hex[:5])
    saving_turn = await _chat(f"Please remember that my nickname is {nickname}.")
    [call] = saving_turn.named("save_memory")
    assert call.succeeded
    assert (await _stored_memory(_saved_memory_id(call)))["kind"] == "core"

    turn = await _chat("What is my nickname?")

    assert all(call.succeeded for call in turn.calls)
    assert nickname.lower() in html.unescape(turn.answer).lower()
