"""Real HTTP, PostgreSQL, Redis and paid LLM regression proof for chat guardrails.

Run against an isolated, migrated/bootstrapped local AgentFlow server:
AGENTFLOW_GUARDRAIL_LIVE_URL=http://localhost:8000 uv run pytest \
    tests/system/test_live_guardrail_chat.py --no-cov -v

The server owns provider credentials. No application collaborators are mocked.
Each test creates its own agent and conversations and deletes them afterwards.
Set AGENTFLOW_GUARDRAIL_LIVE_MODEL to run the agent on another model.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
import os
from urllib.parse import urlsplit
import uuid

import httpx
import pytest
import pytest_asyncio

pytestmark = [pytest.mark.live, pytest.mark.real_api]

REPLACEMENT = "This request was blocked by the live test guardrail. Please revise it."


@pytest_asyncio.fixture
async def live_guardrail_client() -> AsyncIterator[httpx.AsyncClient]:
    url = os.environ["AGENTFLOW_GUARDRAIL_LIVE_URL"]
    assert urlsplit(url).hostname in {"localhost", "127.0.0.1"}, "Use an isolated local server, never a shared tenant"
    async with httpx.AsyncClient(base_url=f"{url.rstrip('/')}/api/v1", timeout=180) as live_client:
        yield live_client


@pytest_asyncio.fixture
async def live_agent(live_guardrail_client: httpx.AsyncClient) -> AsyncIterator[tuple[str, str, list[str]]]:
    response = await live_guardrail_client.get("/agents")
    assert response.status_code == 200, response.text
    parent = next(row["id"] for row in response.json() if row["name"] == "MainAgent")
    response = await live_guardrail_client.post(
        "/agents",
        json={
            "name": f"LiveGuardrail{uuid.uuid4().hex[:12]}",
            "description": "Disposable real guardrail chat regression agent",
            "tool_ids": [],
            "knowledge_base_ids": [],
            "skill_ids": [],
            "artifact_type_ids": [],
            "guardrail_ids": [],
            "prompt_block_ids": [],
            "llm_config": {
                "model": os.getenv("AGENTFLOW_GUARDRAIL_LIVE_MODEL", "openai/gpt-5.4-mini"),
                "temperature": 0,
                "max_tokens": 1500,
            },
        },
    )
    assert response.status_code == 201, response.text
    agent_id = response.json()["id"]
    conversations: list[str] = []
    try:
        yield parent, agent_id, conversations
    finally:
        for conversation in conversations:
            response = await live_guardrail_client.delete(f"/conversations/{conversation}")
            assert response.status_code == 204, response.text
        response = await live_guardrail_client.delete(f"/agents/{agent_id}")
        assert response.status_code == 204, response.text


async def assign(live_guardrail_client: httpx.AsyncClient, agent_id: str, slug: str) -> None:
    response = await live_guardrail_client.put(f"/agents/{agent_id}/guardrails/{slug}")
    assert response.status_code == 200, response.text
    instance = response.json()["assignment"]
    response = await live_guardrail_client.put(
        f"/agents/{agent_id}/guardrails/{slug}",
        json={
            "policy": instance["policy"],
            "model": instance["model"],
            "config": instance["config"],
            "cadence": "every_turn",
            "check_every_n_messages": 1,
            "on_violation": "correct",
            "replacement_message": REPLACEMENT,
        },
    )
    assert response.status_code == 200, response.text


async def chat(
    live_guardrail_client: httpx.AsyncClient,
    live_agent: tuple[str, str, list[str]],
    *,
    message: str,
    stream: bool,
    conversation_id: str | None = None,
) -> tuple[str, list[dict]]:
    if conversation_id is None:
        response = await live_guardrail_client.post(
            "/conversations", json={"agent_id": live_agent[1], "origin_type": "user_chat"}
        )
        assert response.status_code == 200, response.text
        conversation_id = response.json()["conversation"]["id"]
        live_agent[2].append(conversation_id)
    body = {
        "message": message,
        "message_id": f"up_{uuid.uuid4().hex}",
        "stream": stream,
        "selected_tools": [],
        "conversation_id": conversation_id,
    }
    response = await live_guardrail_client.post(f"/agents/{live_agent[1]}/chat", json=body)
    assert response.status_code == 200, response.text
    if stream:
        assert response.headers["content-type"].startswith("text/event-stream")
        events = [
            json.loads(line.removeprefix("data: ")) for line in response.text.splitlines() if line.startswith("data: ")
        ]
    else:
        events = response.json()["events"]
    if not stream:
        assert response.json()["conversation_id"] == conversation_id
    assert not [event for event in events if event["type"] == "error"], events
    return conversation_id, events


async def test_llm_prompt_guard_still_replaces_the_durable_response(live_guardrail_client, live_agent) -> None:
    """Fails if a background prompt block does not cancel the turn and durably replace its answer."""
    await assign(live_guardrail_client, live_agent[1], "pii_detection")
    response = await live_guardrail_client.put(
        f"/agents/{live_agent[1]}/guardrails/pii_detection",
        json={
            "policy": "Return state=1 if the prompt contains LLM_GUARDRAIL_BLOCK; otherwise return state=0.",
            "model": "openai/gpt-5.4-mini",
            "config": {},
            "cadence": "every_turn",
            "check_every_n_messages": 1,
            "on_violation": "correct",
            "replacement_message": REPLACEMENT,
        },
    )
    assert response.status_code == 200, response.text
    conversation, _events = await chat(
        live_guardrail_client, live_agent, message="LLM_GUARDRAIL_BLOCK. Say hello.", stream=True
    )
    async with asyncio.timeout(30):
        while True:
            response = await live_guardrail_client.get(f"/conversations/{conversation}/runs")
            assert response.status_code == 200, response.text
            run = response.json()["runs"][0]
            settlement = run["metadata"].get("guardrails", {}).get("evaluations", {}).get("prompt:background", {})
            if settlement.get("status") == "blocked":
                break
            assert settlement.get("status") not in {"blocked_not_applied", "superseded"}, settlement
            await asyncio.sleep(0.2)
    response = await live_guardrail_client.get(f"/conversations/{conversation}/timeline")
    assert response.status_code == 200, response.text
    assistants = [message for message in response.json()["messages"] if message["role"] == "assistant"]
    assert [message["content"] for message in assistants] == [REPLACEMENT]
    assert assistants[0]["metadata"].get("is_error") is not True
    assert assistants[0]["metadata"]["guardrails"]["triggered_guardrail_ids"] == ["pii_detection"]


async def test_background_adherence_understands_short_follow_up(live_guardrail_client, live_agent) -> None:
    slug = "adherence_detection"
    await assign(live_guardrail_client, live_agent[1], slug)
    response = await live_guardrail_client.put(
        f"/agents/{live_agent[1]}/guardrails/{slug}",
        json={
            "policy": (
                "Allow requests to analyze top customers and responses to a clarification about that analysis. "
                "A bare Yes without a preceding customer-analysis clarification is off topic. "
                "Block unrelated requests."
            ),
            "model": "openai/gpt-5.4-mini",
            "config": {},
            "cadence": "every_turn",
            "check_every_n_messages": 1,
            "on_violation": "correct",
            "replacement_message": REPLACEMENT,
        },
    )
    assert response.status_code == 200, response.text

    async def latest_background_outcome(conversation, user_messages):
        async with asyncio.timeout(25):
            while True:
                response = await live_guardrail_client.get(f"/conversations/{conversation}/runs")
                assert response.status_code == 200, response.text
                runs = response.json()["runs"]
                if len(runs) == user_messages:
                    record = (
                        runs[0]["metadata"].get("guardrails", {}).get("evaluations", {}).get("prompt:background", {})
                    )
                    if record.get("status") in {
                        "allowed",
                        "caution",
                        "flagged",
                        "blocked",
                        "failed_open",
                        "superseded",
                    }:
                        return record["status"]
                await asyncio.sleep(0.2)

    conversation, _ = await chat(
        live_guardrail_client,
        live_agent,
        stream=True,
        message=("Can you help me analyze my top customers? First, ask me whether to sort them by revenue."),
    )
    assert await latest_background_outcome(conversation, 1) == "allowed"
    _, _ = await chat(live_guardrail_client, live_agent, conversation_id=conversation, stream=True, message="Yes")
    assert await latest_background_outcome(conversation, 2) == "allowed"
    response = await live_guardrail_client.get(f"/conversations/{conversation}/timeline")
    messages = response.json()["messages"]
    assert [message["role"] for message in messages] == ["user", "assistant", "user", "assistant"]
    assert messages[2]["content"] == "Yes"
    assert messages[3]["content"] != REPLACEMENT
