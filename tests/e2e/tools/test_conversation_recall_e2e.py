"""Live MainAgent journeys that must pick the right conversation reader and carry what it found.

Requires a running AgentFlow API with a real LLM. The server is ``AGENTFLOW_E2E_BASE_URL`` (default
``http://localhost:8000``). Requests authenticate with ``AGENTFLOW_E2E_BEARER_TOKEN`` when set; otherwise the server
must run with ``DEV_AUTH_BYPASS=true``. Each journey seeds its own conversations through the chat API with a unique
codename, so runs never see each other's records. Assertions are structural: which tools ran, their validated
arguments, terminal success, and the recalled fact in the answer.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from typing import Any
import uuid

import httpx
import pytest

from agentflow_core.first_party.builtins.read_conversation import read_conversation
from agentflow_core.first_party.builtins.search_current_conversation import search_current_conversation
from agentflow_core.first_party.builtins.search_past_conversations import search_past_conversations

pytestmark = [pytest.mark.e2e, pytest.mark.real_api, pytest.mark.live]

_BASE_URL = os.environ.get("AGENTFLOW_E2E_BASE_URL", "http://localhost:8000").rstrip("/")
_BEARER_TOKEN = os.environ.get("AGENTFLOW_E2E_BEARER_TOKEN")
_TURN_TIMEOUT_SECONDS = 240.0
_SWITCHED_MODEL = os.environ.get("AGENTFLOW_E2E_SWITCHED_MODEL", "anthropic/claude-sonnet-4-6")


@dataclass
class ToolCall:
    name: str
    arguments: dict[str, Any]
    result: Any = None
    succeeded: bool = False


@dataclass
class ChatTurn:
    conversation_id: str
    answer: str = ""
    root_succeeded: bool = False
    tool_calls: list[ToolCall] = field(default_factory=list)

    def calls(self, name: str) -> list[ToolCall]:
        return [call for call in self.tool_calls if call.name == name]


def _headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if _BEARER_TOKEN:
        headers["Authorization"] = f"Bearer {_BEARER_TOKEN}"
    return headers


def _json_object(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(_TURN_TIMEOUT_SECONDS, connect=10.0))


async def _main_agent_id(client: httpx.AsyncClient) -> str:
    try:
        response = await client.get(f"{_BASE_URL}/api/v1/agents", headers=_headers())
    except httpx.ConnectError:
        pytest.fail(f"conversation recall E2E requires a running AgentFlow API at {_BASE_URL}")
    assert response.status_code == 200, response.text[:500]
    payload = response.json()
    agents = payload if isinstance(payload, list) else payload.get("agents", payload.get("data"))
    matches = [agent for agent in agents if agent.get("name") == "MainAgent"]
    assert len(matches) == 1
    return str(matches[0]["id"])


async def _chat(message: str, *, conversation_id: str | None = None, model: str | None = None) -> ChatTurn:
    """Stream one MainAgent turn, then read the turn's child calls from the persisted conversation timeline.

    The live chat stream carries only root-level start/end events; child tool starts, inputs, and results are
    persisted and served by ``GET /api/v1/conversations/{id}/timeline`` as ``unifiedEvents``. Only events of the
    last timeline message (this turn) are collected.
    """
    async with _client() as client:
        agent_id = await _main_agent_id(client)
        body: dict[str, Any] = {"message": message, "message_id": f"e2e_msg_{uuid.uuid4().hex[:12]}", "stream": True}
        if conversation_id is not None:
            body["conversation_id"] = conversation_id
        if model is not None:
            body["model"] = model
        answer = ""
        root_succeeded = False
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
                    answer = content["result"]
                    root_succeeded = True
        assert root_succeeded, "MainAgent turn did not reach a successful root END event"
        assert conversation_id is not None
        timeline = await client.get(f"{_BASE_URL}/api/v1/conversations/{conversation_id}/timeline", headers=_headers())
        assert timeline.status_code == 200, timeline.text[:500]

    turn = ChatTurn(conversation_id=conversation_id, answer=answer, root_succeeded=root_succeeded)
    calls_by_id: dict[str, ToolCall] = {}
    for event in timeline.json()["messages"][-1].get("unifiedEvents", []):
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


async def _compress(conversation_id: str) -> None:
    """Summarize the conversation's older turns out of the live window through the user-facing compress action."""
    async with _client() as client:
        agent_id = await _main_agent_id(client)
        async with client.stream(
            "POST",
            f"{_BASE_URL}/api/v1/agents/{agent_id}/conversations/{conversation_id}/compress",
            headers=_headers(),
        ) as response:
            assert response.status_code == 200, (await response.aread()).decode()[:500]
            events = [json.loads(line[6:]) async for line in response.aiter_lines() if line.startswith("data: ")]
    assert [event for event in events if event.get("type") == "error"] == []


def _codename() -> str:
    return f"Bluefin-{uuid.uuid4().hex[:6].upper()}"


async def _seed_past_renewal(codename: str) -> str:
    seeded = await _chat(
        f"For our records: the Acme renewal under codename {codename} closed at an 8% discount for a two-year "
        "term. Just acknowledge in one short sentence; do not save anything to memory."
    )
    return seeded.conversation_id


async def test_main_agent_recalls_an_earlier_conversation_with_search_past_conversations() -> None:
    """Fails when MainAgent does not search past conversations for a fact only an earlier chat holds."""
    codename = _codename()
    past_id = await _seed_past_renewal(codename)

    turn = await _chat(f"In an earlier chat we closed the {codename} Acme renewal. What discount did we agree?")

    searches = turn.calls("search_past_conversations")
    assert searches
    for search in searches:
        search_past_conversations.get().args_schema.model_validate(search.arguments)
    assert any(search.succeeded and past_id in str(search.result) for search in searches)
    assert "8%" in turn.answer


async def test_main_agent_reads_a_found_past_conversation_with_read_conversation() -> None:
    """Fails when MainAgent cannot chain a past-conversation search into read_conversation with the header id."""
    codename = _codename()
    past_id = await _seed_past_renewal(codename)

    turn = await _chat(
        f"Find our earlier chat about the {codename} Acme renewal and read that whole conversation, "
        "then quote the first message I sent in it word for word."
    )

    reads = turn.calls("read_conversation")
    assert turn.calls("search_past_conversations")
    assert reads
    for read in reads:
        read_conversation.get().args_schema.model_validate(read.arguments)
    assert any(read.succeeded and read.arguments["target_conversation_id"] == past_id for read in reads)
    assert codename in turn.answer


async def test_main_agent_searches_the_current_conversation_after_compaction() -> None:
    """Fails when MainAgent cannot recover a compacted-out detail of this chat, or looks in past conversations."""
    codes = [f"KA-{uuid.uuid4().hex[:6].upper()}" for _ in range(25)]
    first = await _chat(
        f"Kestrel audit batch codes, in order: {', '.join(codes)}. Reply with just 'noted'; do not save to memory."
    )
    for topic in ("otters", "glaciers", "lighthouses", "cacti", "comets"):
        await _chat(f"Give me one short fact about {topic}.", conversation_id=first.conversation_id)
    await _compress(first.conversation_id)

    # Switching models ends the provider-side response chain, so this turn runs on the compacted history:
    # the summary plus the recent tail, without the first message.
    turn = await _chat(
        "In the Kestrel audit batch-code list I gave at the start of this chat, what was the seventeenth code?",
        conversation_id=first.conversation_id,
        model=_SWITCHED_MODEL,
    )

    searches = turn.calls("search_current_conversation")
    assert searches
    for search in searches:
        search_current_conversation.get().args_schema.model_validate(search.arguments)
    assert turn.calls("search_past_conversations") == []
    assert codes[16] in turn.answer


async def test_main_agent_answers_a_saved_preference_without_searching_past_conversations() -> None:
    """Fails when MainAgent treats a durable user preference as a past-conversation search."""
    unit = f"Furlong-{uuid.uuid4().hex[:4].upper()}"
    await _chat(f"Please remember permanently: I prefer distances reported in {unit} units.")

    turn = await _chat("Which distance unit do I prefer?")

    assert turn.calls("search_past_conversations") == []
    assert unit in turn.answer
