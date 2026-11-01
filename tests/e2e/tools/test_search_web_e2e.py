"""Live MainAgent journeys that must choose ``search_web`` (or not) and carry its citations.

Requires a running AgentFlow API with a real LLM and a tenant Perplexity key. The server is
``AGENTFLOW_E2E_BASE_URL`` (default ``http://localhost:8000``). Requests authenticate with
``AGENTFLOW_E2E_BEARER_TOKEN`` when set; otherwise the server must run with ``DEV_AUTH_BYPASS=true``.
Assertions are structural: which tools ran, their validated arguments, terminal success, and citation carry-through.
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

from tools.research.search_web import search_web

pytestmark = [pytest.mark.e2e, pytest.mark.real_api, pytest.mark.live]

_BASE_URL = os.environ.get("AGENTFLOW_E2E_BASE_URL", "http://localhost:8000").rstrip("/")
_BEARER_TOKEN = os.environ.get("AGENTFLOW_E2E_BEARER_TOKEN")
_TURN_TIMEOUT_SECONDS = 240.0
_CITE_URL_RE = re.compile(r"<cite\b[^>]*\burl=\"([^\"]+)\"")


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

    The live chat stream carries only root-level start/end events; child tool starts, inputs, and results are
    persisted and served by ``GET /api/v1/conversations/{id}/timeline`` as ``unifiedEvents``.
    """
    turn = ChatTurn()
    conversation_id: str | None = None
    async with httpx.AsyncClient(timeout=httpx.Timeout(_TURN_TIMEOUT_SECONDS, connect=10.0)) as client:
        try:
            agent_id = await _main_agent_id(client)
        except httpx.ConnectError:
            pytest.fail(f"search_web E2E requires a running AgentFlow API at {_BASE_URL}")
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


async def test_main_agent_answers_a_current_fact_with_one_cited_search_web_call() -> None:
    """Fails when MainAgent stops using search_web for a current fact or drops its returned citation URL."""
    turn = await _chat("What is the latest stable PostgreSQL release? Cite your source.")

    searches = turn.calls("search_web")
    assert len(searches) == 1
    search = searches[0]
    search_web.get().args_schema.model_validate(search.arguments)
    assert search.succeeded
    assert search.result["type"] == "search_web_result"
    returned_urls = {source["citation"]["url"] for source in search.result["sources"]}
    cited_urls = {html.unescape(url) for url in _CITE_URL_RE.findall(turn.answer)}
    assert returned_urls & cited_urls


async def test_main_agent_reads_a_given_url_instead_of_searching() -> None:
    """Fails when MainAgent searches the web for a page the user already linked."""
    turn = await _chat("Summarize https://www.postgresql.org/docs/release/")

    assert turn.calls("get_url_context")
    assert turn.calls("search_web") == []


async def test_main_agent_answers_a_quick_news_question_without_deep_research() -> None:
    """Fails when MainAgent escalates a quick news lookup to deep_research or skips the web search."""
    turn = await _chat("Quick check: what is one notable technology news headline from this week?")

    assert turn.calls("search_web")
    assert turn.calls("deep_research") == []
