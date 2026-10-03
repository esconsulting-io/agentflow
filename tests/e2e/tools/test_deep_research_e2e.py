"""Live MainAgent -> ResearchAgent journeys: requested deep research runs and carries its citations; a single fact
does not escalate to ``deep_research``.

Requires a running AgentFlow API with a real LLM and a tenant Perplexity key. The server is
``AGENTFLOW_E2E_BASE_URL`` (default ``http://localhost:8000``). Requests authenticate with
``AGENTFLOW_E2E_BEARER_TOKEN`` when set; otherwise the server must run with ``DEV_AUTH_BYPASS=true``.
Assertions are structural: which agents and tools ran, their validated arguments, terminal success, and citation
carry-through.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import html
import json
import os
from typing import Any
import uuid

import httpx
import pytest

from tools.research.deep_research import deep_research

pytestmark = [pytest.mark.e2e, pytest.mark.real_api, pytest.mark.live]

_BASE_URL = os.environ.get("AGENTFLOW_E2E_BASE_URL", "http://localhost:8000").rstrip("/")
_BEARER_TOKEN = os.environ.get("AGENTFLOW_E2E_BEARER_TOKEN")
_TURN_TIMEOUT_SECONDS = 600.0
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


async def _main_agent_id(client: httpx.AsyncClient) -> str:
    response = await client.get(f"{_BASE_URL}/api/v1/agents", headers=_headers())
    assert response.status_code == 200, response.text[:500]
    payload = response.json()
    agents = payload if isinstance(payload, list) else payload.get("agents", payload.get("data"))
    matches = [agent for agent in agents if agent.get("name") == "MainAgent"]
    assert len(matches) == 1
    return str(matches[0]["id"])


async def _chat(message: str) -> ChatTurn:
    """Stream one MainAgent turn, then read its child calls from the persisted conversation timeline.

    The live chat stream carries only root-level start/end events; sub-agent and tool starts, inputs, and results
    are persisted and served by ``GET /api/v1/conversations/{id}/timeline`` as ``unifiedEvents``.
    """
    turn = ChatTurn()
    conversation_id: str | None = None
    async with httpx.AsyncClient(timeout=httpx.Timeout(_TURN_TIMEOUT_SECONDS, connect=10.0)) as client:
        try:
            agent_id = await _main_agent_id(client)
        except httpx.ConnectError:
            pytest.fail(f"deep_research E2E requires a running AgentFlow API at {_BASE_URL}")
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


def _deep_research_source_urls(result: dict[str, Any]) -> set[str]:
    """Source URLs from the timeline result; the inline payload and the cached summary both carry ``sources``."""
    return {source["url"] for source in result["sources"]}


def _only_research_agent_call(turn: ChatTurn) -> Call:
    research_agents = turn.named("ResearchAgent")
    assert len(research_agents) == 1
    return research_agents[0]


async def test_main_agent_delegates_requested_deep_research_and_cites_its_sources() -> None:
    """Fails when an explicit deep-research request skips deep_research or drops its returned source URLs.

    The request names deep research because, for a multi-part question alone, ResearchAgent may correctly answer
    with a series of search_web calls; this test pins the deep_research contract, not that model preference.
    """
    turn = await _chat(
        "Use ResearchAgent to run deep research on how pgvector and pgvecto.rs differ in licensing, index types, and "
        "maintenance activity. Wait for the research to finish, then answer with source links."
    )

    research_agent = _only_research_agent_call(turn)
    runs = [call for call in turn.named("deep_research") if call.parent_call_id == research_agent.call_id]
    assert len(runs) >= 1
    run = runs[0]
    deep_research.get().args_schema.model_validate(
        {key: value for key, value in run.arguments.items() if key != "blocking"}
    )
    assert run.succeeded
    returned_urls = _deep_research_source_urls(run.result)
    assert returned_urls
    answer = html.unescape(turn.answer)
    assert any(url in answer for url in returned_urls)


async def test_research_agent_answers_a_single_fact_with_search_web_not_deep_research() -> None:
    """Fails when ResearchAgent escalates a single-fact lookup to deep_research or skips the web search."""
    turn = await _chat("Ask ResearchAgent: what year was SQLite first released?")

    research_agent = _only_research_agent_call(turn)
    assert [call for call in turn.named("search_web") if call.parent_call_id == research_agent.call_id]
    assert turn.named("deep_research") == []
