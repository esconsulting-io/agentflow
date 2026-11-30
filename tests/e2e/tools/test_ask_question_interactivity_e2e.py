"""A question answer continues the same idle chat through ordinary input.

Requires a running AgentFlow API with a real LLM. The server is ``AGENTFLOW_E2E_BASE_URL`` (default
``http://localhost:8000``). Requests authenticate with ``AGENTFLOW_E2E_BEARER_TOKEN`` when set; otherwise the
server must run with ``DEV_AUTH_BYPASS=true``. The answer goes through the real ``POST /questions/{id}/respond``.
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
_ANSWER = "Q3 2026"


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


async def test_answer_continues_the_same_idle_chat_once() -> None:
    async with httpx.AsyncClient(timeout=httpx.Timeout(_TURN_TIMEOUT_SECONDS, connect=10.0)) as client:
        agent_id = await _main_agent_id(client)
        request_id = None
        question_id = None
        conversation_id = None
        async with client.stream(
            "POST",
            f"{_BASE_URL}/api/v1/agents/{agent_id}/chat",
            json={
                "message": (
                    "Use ask_question once to ask which fiscal quarter I mean. After I answer, repeat the quarter."
                ),
                "message_id": f"e2e_msg_{uuid.uuid4().hex[:12]}",
                "stream": True,
            },
            headers=_headers(),
        ) as response:
            assert response.status_code == 200
            async for line in response.aiter_lines():
                if not line.startswith("data: "):
                    continue
                event = json.loads(line[6:])
                content = event.get("content")
                if event.get("type") == "stream_accepted":
                    conversation_id = content["conversation_id"]
                if event.get("type") == "question_required":
                    request_id = content["id"]
                    [question] = content["questions"]
                    question_id = question["id"]
                    assert content["wait_for_answer"] is False
        assert conversation_id and request_id and question_id

        async def assistant_replies() -> list[str]:
            result = await client.get(
                f"{_BASE_URL}/api/v1/conversations/{conversation_id}/timeline",
                headers=_headers(),
            )
            assert result.status_code == 200, result.text[:500]
            return [
                message["content"]
                for message in result.json()["messages"]
                if message.get("role") == "assistant"
                and isinstance(message.get("content"), str)
                and message["content"].strip()
            ]

        before = await assistant_replies()
        answered = await client.post(
            f"{_BASE_URL}/api/v1/questions/{request_id}/respond",
            json={"answers": {question_id: _ANSWER}},
            headers=_headers(),
        )
        assert answered.status_code == 200, answered.text[:500]
        deadline = asyncio.get_running_loop().time() + _TURN_TIMEOUT_SECONDS
        while True:
            replies = await assistant_replies()
            metadata = await client.get(
                f"{_BASE_URL}/api/v1/conversations/{conversation_id}",
                headers=_headers(),
            )
            assert metadata.status_code == 200
            if len(replies) > len(before) and not metadata.json()["has_active_generation"]:
                break
            assert asyncio.get_running_loop().time() < deadline, "The answer never received a reply"
            await asyncio.sleep(1)
        assert len(replies) == len(before) + 1
        assert "Q3" in replies[-1]
