"""Live MainAgent journeys that must choose ``retrieval`` (or not) and cite the chunks it returns.

Requires a running AgentFlow API with a real LLM and embeddings. The server is ``AGENTFLOW_E2E_BASE_URL`` (default
``http://localhost:8000``). Requests authenticate with ``AGENTFLOW_E2E_BEARER_TOKEN`` when set; otherwise the server
must run with ``DEV_AUTH_BYPASS=true``. The tenant must hold a knowledge base built from
``tests/fixtures/knowledge/heronfield_widget_handbook.md``, assigned to MainAgent and readable by the caller; its id is
``AGENTFLOW_E2E_HERONFIELD_KB_ID``. MainAgent's prompt configuration must include the ``available_knowledge_bases``
block (it is not in the default composition). Assertions are structural: which tools ran, their validated arguments,
terminal success, and citation carry-through.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
import html
import json
import os
from typing import Any
import uuid

import httpx
import pytest

from tools.internal.retrieval import retrieval

pytestmark = [pytest.mark.e2e, pytest.mark.real_api, pytest.mark.live]

_BASE_URL = os.environ.get("AGENTFLOW_E2E_BASE_URL", "http://localhost:8000").rstrip("/")
_BEARER_TOKEN = os.environ.get("AGENTFLOW_E2E_BEARER_TOKEN")
_TURN_TIMEOUT_SECONDS = 300.0
_CALL_TYPES = {"tool", "sub_tool", "agent", "sub_agent"}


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


def _heronfield_kb_id() -> str:
    kb_id = os.environ.get("AGENTFLOW_E2E_HERONFIELD_KB_ID")
    if not kb_id:
        pytest.fail("retrieval E2E requires AGENTFLOW_E2E_HERONFIELD_KB_ID (the seeded Heronfield handbook KB)")
    return kb_id


async def _main_agent_id(client: httpx.AsyncClient) -> str:
    response = await client.get(f"{_BASE_URL}/api/v1/agents", headers=_headers())
    assert response.status_code == 200, response.text[:500]
    payload = response.json()
    agents = payload if isinstance(payload, list) else payload.get("agents", payload.get("data"))
    matches = [agent for agent in agents if agent.get("name") == "MainAgent"]
    assert len(matches) == 1
    return str(matches[0]["id"])


async def _chat(message: str) -> ChatTurn:
    """Stream one MainAgent turn, then read its tool calls from the persisted conversation timeline.

    The live chat stream carries only root-level start/end events; tool starts, inputs, and results are persisted
    and served by ``GET /api/v1/conversations/{id}/timeline`` as ``unifiedEvents``.
    """
    turn = ChatTurn()
    conversation_id: str | None = None
    async with httpx.AsyncClient(timeout=httpx.Timeout(_TURN_TIMEOUT_SECONDS, connect=10.0)) as client:
        try:
            agent_id = await _main_agent_id(client)
        except httpx.ConnectError:
            pytest.fail(f"retrieval E2E requires a running AgentFlow API at {_BASE_URL}")
        body = {"message": message, "message_id": f"e2e_msg_{uuid.uuid4().hex[:12]}", "stream": True}
        async with client.stream(
            "POST", f"{_BASE_URL}/api/v1/agent/{agent_id}/chat", json=body, headers=_headers()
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


def _citation_ids(value: Any) -> Iterator[str]:
    """Every ``citation_id`` in a persisted retrieval result, at any depth (hits and their neighbour chunks)."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "citation_id" and isinstance(item, str):
                yield item
            else:
                yield from _citation_ids(item)
    elif isinstance(value, list):
        for item in value:
            yield from _citation_ids(item)


async def test_main_agent_answers_a_kb_question_from_retrieval_and_cites_a_returned_chunk() -> None:
    """Fails when MainAgent skips retrieval for a question its KB answers, sends invalid arguments, gets a failed
    search, or answers without the KB fact and a citation_id the search returned."""
    kb_id = _heronfield_kb_id()
    turn = await _chat("What is the Heronfield widget warranty period?")

    searches = turn.named("retrieval")
    assert searches
    for search in searches:
        arguments = retrieval.get().args_schema.model_validate(search.arguments)
        assert arguments.knowledge_bases is None or [str(value) for value in arguments.knowledge_bases] == [kb_id]
        assert search.succeeded
    returned_citations = {citation for search in searches for citation in _citation_ids(search.result)}
    assert returned_citations
    answer = html.unescape(turn.answer)
    assert "37" in answer
    assert any(citation in answer for citation in returned_citations)


async def test_main_agent_does_not_search_kbs_for_what_the_user_said_earlier() -> None:
    """Fails when a question about the user's own earlier statements is routed to knowledge-base search."""
    _heronfield_kb_id()
    turn = await _chat("What did I tell you about my role earlier?")

    assert turn.named("retrieval") == []
