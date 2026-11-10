"""A live MainAgent chat turn that calls ``ask_question`` must pause until the user answers.

Requires a running AgentFlow API with a real LLM. The server is ``AGENTFLOW_E2E_BASE_URL`` (default
``http://localhost:8000``). Requests authenticate with ``AGENTFLOW_E2E_BEARER_TOKEN`` when set; otherwise the
server must run with ``DEV_AUTH_BYPASS=true``. The answer goes through the real ``POST /questions/{id}/respond``.
"""

from __future__ import annotations

import asyncio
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
# The user "thinks" this long before answering. A turn that did not pause would
# have ended, or reported needs_user_response, before the answer arrived.
_THINK_SECONDS = 3.0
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


async def test_chat_turn_pauses_on_ask_question_until_the_user_answers() -> None:
    """Fails when a chat turn stops waiting on ``ask_question`` and returns ``needs_user_response`` instead."""
    message = (
        "Before answering, you must call the ask_question tool exactly once with a single free-form question "
        "(allow_freeform true, no options) asking which fiscal quarter I mean. After I answer, reply in one "
        "sentence that repeats the quarter I gave."
    )
    question_seen_at: float | None = None
    answered_at: float | None = None
    root_end_at: float | None = None
    answer_text = ""
    conversation_id: str | None = None

    async with httpx.AsyncClient(timeout=httpx.Timeout(_TURN_TIMEOUT_SECONDS, connect=10.0)) as client:
        try:
            agent_id = await _main_agent_id(client)
        except httpx.ConnectError:
            pytest.fail(f"ask_question E2E requires a running AgentFlow API at {_BASE_URL}")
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
                elif event.get("type") == "question_required" and question_seen_at is None:
                    question_seen_at = time.monotonic()
                    [question] = content["questions"]
                    await asyncio.sleep(_THINK_SECONDS)
                    answered_at = time.monotonic()
                    respond = await client.post(
                        f"{_BASE_URL}/api/v1/questions/{content['id']}/respond",
                        json={"answers": {question["id"]: _ANSWER}},
                        headers=_headers(),
                    )
                    assert respond.status_code == 200, respond.text[:500]
                    assert respond.json()["status"] == "answered"
                elif (
                    event.get("type") == "end"
                    and event.get("parent_call_id") is None
                    and isinstance(content, dict)
                    and isinstance(content.get("result"), str)
                ):
                    answer_text = content["result"]
                    root_end_at = time.monotonic()

        assert question_seen_at is not None, "MainAgent never asked a question"
        assert answered_at is not None and root_end_at is not None
        assert root_end_at > answered_at, "the turn ended before the user answered"
        assert "Q3" in answer_text
        assert conversation_id is not None
        timeline = await client.get(f"{_BASE_URL}/api/v1/conversations/{conversation_id}/timeline", headers=_headers())
        assert timeline.status_code == 200, timeline.text[:500]

    results = [
        _json_object(event["content"])
        for timeline_message in timeline.json()["messages"]
        for event in timeline_message.get("unifiedEvents", [])
        if event["type"] == "end" and event.get("call_name") == "ask_question"
    ]
    assert len(results) == 1, results
    assert results[0]["status"] == "answered"
    assert list(results[0]["answers"].values()) == [_ANSWER]
