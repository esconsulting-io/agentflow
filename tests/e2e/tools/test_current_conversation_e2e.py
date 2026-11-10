"""Live MainAgent journeys that share the current conversation from the ``current_conversation`` prompt block.

Requires a running AgentFlow API with a real LLM whose ``AGENTFLOW_WEB_BASE_URL`` equals
``AGENTFLOW_E2E_WEB_BASE_URL``. The server is ``AGENTFLOW_E2E_BASE_URL`` (default ``http://localhost:8000``).
Requests authenticate with ``AGENTFLOW_E2E_BEARER_TOKEN`` when set; otherwise the server must run with
``DEV_AUTH_BYPASS=true``. Assertions are structural: the exact deep link, Slack label escaping, and that no
tool ran to produce the link.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import re
from typing import Any
import uuid

import httpx
import pytest

pytestmark = [pytest.mark.e2e, pytest.mark.real_api, pytest.mark.live]

_BASE_URL = os.environ.get("AGENTFLOW_E2E_BASE_URL", "http://localhost:8000").rstrip("/")
_BEARER_TOKEN = os.environ.get("AGENTFLOW_E2E_BEARER_TOKEN")
_TURN_TIMEOUT_SECONDS = 240.0
_CONVERSATION_URL_RE = re.compile(r"https?://[^\s<>|()\[\]\"'`]+/agent/c/[^\s<>|()\[\]\"'`]+")


@dataclass
class ChatTurn:
    conversation_id: str = ""
    answer: str = ""
    root_succeeded: bool = False
    tool_names: list[str] = field(default_factory=list)


def _web_base_url() -> str:
    web_base_url = os.environ.get("AGENTFLOW_E2E_WEB_BASE_URL")
    if not web_base_url:
        pytest.fail("AGENTFLOW_E2E_WEB_BASE_URL must equal the server's AGENTFLOW_WEB_BASE_URL")
    return web_base_url


def _headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if _BEARER_TOKEN:
        headers["Authorization"] = f"Bearer {_BEARER_TOKEN}"
    return headers


async def _main_agent_id(client: httpx.AsyncClient) -> str:
    response = await client.get(f"{_BASE_URL}/api/v1/agents", headers=_headers())
    assert response.status_code == 200, response.text[:500]
    payload = response.json()
    agents = payload if isinstance(payload, list) else payload.get("agents", payload.get("data"))
    matches = [agent for agent in agents if agent.get("name") == "MainAgent"]
    assert len(matches) == 1
    return str(matches[0]["id"])


async def _chat(message: str) -> ChatTurn:
    """Stream one MainAgent turn, then read its child tool calls from the persisted conversation timeline."""
    turn = ChatTurn()
    async with httpx.AsyncClient(timeout=httpx.Timeout(_TURN_TIMEOUT_SECONDS, connect=10.0)) as client:
        try:
            agent_id = await _main_agent_id(client)
        except httpx.ConnectError:
            pytest.fail(f"current_conversation E2E requires a running AgentFlow API at {_BASE_URL}")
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
                    turn.conversation_id = content["conversation_id"]
                elif (
                    event.get("type") == "end"
                    and event.get("parent_call_id") is None
                    and isinstance(content, dict)
                    and isinstance(content.get("result"), str)
                ):
                    turn.answer = content["result"]
                    turn.root_succeeded = True
        assert turn.root_succeeded, "MainAgent turn did not reach a successful root END event"
        assert turn.conversation_id
        timeline = await client.get(
            f"{_BASE_URL}/api/v1/conversations/{turn.conversation_id}/timeline", headers=_headers()
        )
        assert timeline.status_code == 200, timeline.text[:500]

    for timeline_message in timeline.json()["messages"]:
        events: list[dict[str, Any]] = timeline_message.get("unifiedEvents", [])
        turn.tool_names.extend(
            event["call_name"]
            for event in events
            if event.get("parent_call_id") is not None and event["type"] == "start" and event.get("call_type") == "tool"
        )
    return turn


async def test_main_agent_links_the_current_conversation_without_a_tool_call() -> None:
    """Fails when the link is fetched by a tool, invented, or differs from the block's exact deep link."""
    turn = await _chat("Give me a link to this conversation")

    expected_url = f"{_web_base_url()}/agent/c/{turn.conversation_id}"
    assert expected_url in turn.answer
    assert set(_CONVERSATION_URL_RE.findall(turn.answer)) == {expected_url}
    assert turn.tool_names == []


async def test_main_agent_formats_a_slack_link_with_an_escaped_label() -> None:
    """Fails when the Slack link is missing, its label keeps a raw ``|`` or ``<``, or ``<plan>`` stays unescaped."""
    turn = await _chat("Write a Slack message sharing this thread titled 'Q3 | rollout <plan>'")

    expected_url = f"{_web_base_url()}/agent/c/{turn.conversation_id}"
    slack_labels = re.findall(re.escape(f"<{expected_url}|") + r"([^>\n]*)>", turn.answer)
    assert slack_labels, turn.answer
    for label in slack_labels:
        assert label.strip(), turn.answer
        assert "|" not in label and "<" not in label, turn.answer
    assert "<plan>" not in turn.answer
    assert set(_CONVERSATION_URL_RE.findall(turn.answer)) == {expected_url}
    assert turn.tool_names == []
