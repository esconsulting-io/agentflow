"""Real HTTP, PostgreSQL and paid LLM proof that an agent searches a truncated tool result.

Run against an isolated, migrated local AgentFlow server whose tool workspace this
process can write:
AGENTFLOW_CACHED_RESULT_LIVE_URL=http://localhost:8000 \\
AGENTFLOW_TOOL_WORKSPACE_ROOT=<the server's AGENTFLOW_TOOL_WORKSPACE_ROOT> \\
    uv run pytest tests/system/test_live_cached_result_search.py --no-cov -v

The server owns provider credentials. No application collaborators are mocked.
The test owns a disposable agent (only ``read_file`` and ``get_cached_result``),
its conversation, and a workspace file far larger than the model's tool-result
budget whose values come from ``secrets``, so the answer exists only in the
stored tool result. Set AGENTFLOW_CACHED_RESULT_LIVE_MODEL to try another model.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
import json
import os
from pathlib import Path
import secrets
from urllib.parse import urlsplit
import uuid

import httpx
import pytest
import pytest_asyncio

from framework.tools.result_bounding import TRUNCATED_TOOL_RESULT_TYPE, tool_result_budget_chars
from tools.basic.file_operations import TOOL_WORKSPACE_BASE, _safe_workspace_segment

pytestmark = [pytest.mark.system, pytest.mark.live, pytest.mark.real_api, pytest.mark.llm_integration]

MODEL = os.getenv("AGENTFLOW_CACHED_RESULT_LIVE_MODEL", "anthropic/claude-sonnet-4-5-20250929")
PART_COUNT = 4_000
TARGET = "part-03172"


@pytest_asyncio.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    url = os.environ["AGENTFLOW_CACHED_RESULT_LIVE_URL"]
    assert urlsplit(url).hostname in {"localhost", "127.0.0.1"}, "Use an isolated local server, never a shared tenant"
    assert os.environ["AGENTFLOW_TOOL_WORKSPACE_ROOT"], "Point at the server's tool workspace root"
    async with httpx.AsyncClient(base_url=f"{url.rstrip('/')}/api/v1", timeout=300) as live_client:
        yield live_client


@pytest_asyncio.fixture
async def agent(client: httpx.AsyncClient) -> AsyncIterator[str]:
    response = await client.get("/agents")
    assert response.status_code == 200, response.text
    parent = next(row["id"] for row in response.json() if row["name"] == "MainAgent")
    response = await client.get("/agent/tools/catalog")
    assert response.status_code == 200, response.text
    catalog = {row["name"]: row["id"] for row in response.json()}
    response = await client.post(
        f"/agent/{parent}/subagents",
        json={
            "name": f"LiveCachedSearch{uuid.uuid4().hex[:12]}",
            "description": "Disposable real cached-result search regression agent",
            "tool_ids": [catalog["read_file"], catalog["get_cached_result"]],
            "kb_ids": [],
            "skill_ids": [],
            "artifact_ids": [],
            "guardrail_ids": [],
            "block_ids": [],
            "llm_config": {"model": MODEL, "temperature": 0, "max_tokens": 1500},
        },
    )
    assert response.status_code == 201, response.text
    agent_id = response.json()["id"]
    try:
        yield agent_id
    finally:
        response = await client.delete(f"/agent/{parent}/subagents/{agent_id}")
        assert response.status_code == 204, response.text


@pytest_asyncio.fixture
async def conversation(client: httpx.AsyncClient, agent: str) -> AsyncIterator[dict]:
    response = await client.post("/conversations", json={"agent_id": agent, "origin_type": "user_chat"})
    assert response.status_code == 200, response.text
    row = response.json()["conversation"]
    try:
        yield row
    finally:
        response = await client.delete(f"/conversations/{row['id']}")
        assert response.status_code == 200, response.text


@pytest.fixture
def inventory(conversation: dict) -> Iterator[tuple[str, Path]]:
    """A workspace file whose bins are unguessable, so only the stored tool result can answer."""
    bins = {f"part-{index:05d}": secrets.randbelow(900_000) + 100_000 for index in range(PART_COUNT)}
    text = "\n".join(
        f"{part} | bin {bin_number} | qty {secrets.randbelow(500)} | note restock-cycle-{secrets.randbelow(90)}"
        for part, bin_number in bins.items()
    )
    path = TOOL_WORKSPACE_BASE / "syncly" / _safe_workspace_segment(conversation["owner_user_id"], "User")
    path.mkdir(parents=True, exist_ok=True)
    file = path / f"inventory-{uuid.uuid4().hex[:8]}.txt"
    file.write_text(text)
    try:
        yield text, file
    finally:
        file.unlink()


@pytest.mark.asyncio
async def test_agent_searches_a_truncated_tool_result_for_a_fact_beyond_the_preview(
    client, agent, conversation, inventory
) -> None:
    """Fails if a real agent cannot find a fact past a truncated preview by searching the stored result."""
    text, file = inventory
    expected = text.split(f"{TARGET} | bin ", 1)[1].split(" ", 1)[0]
    budget_chars = tool_result_budget_chars(MODEL)
    assert len(text) > 3 * budget_chars
    response = await client.post(
        f"/agent/{agent}/chat",
        json={
            "message": f"Read the workspace file {file.name} and tell me the bin number for {TARGET}. "
            "Answer with just the bin number.",
            "message_id": f"up_{uuid.uuid4().hex}",
            "stream": False,
            "enable_reflection": False,
            "conversation_id": conversation["id"],
        },
    )
    assert response.status_code == 200, response.text
    events = response.json()["events"]
    assert not [event for event in events if event["type"] == "error"], events
    end = next(event for event in events if event["type"] == "end" and not event.get("parent_call_id"))
    assert expected in end["content"]["result"]

    response = await client.get(f"/conversations/{conversation['id']}/trace")
    assert response.status_code == 200, response.text
    snapshots = [call["request_snapshot"] for call in response.json()["calls"] if call["call_id"] == end["call_id"]]
    messages = snapshots[-1]["request_messages"]
    calls = {
        call["id"]: (call["function"]["name"], json.loads(call["function"]["arguments"]))
        for message in messages
        for call in message.get("tool_calls") or []
    }
    results = {message["tool_call_id"]: message["content"] for message in messages if message["role"] == "tool"}

    [read_id] = [call_id for call_id, (name, _) in calls.items() if name == "read_file"]
    read_result = json.loads(results[read_id])
    assert read_result["tool_result_type"] == TRUNCATED_TOOL_RESULT_TYPE
    assert len(results[read_id]) <= budget_chars
    assert TARGET not in read_result["preview"]

    searches = [
        json.loads(results[call_id])
        for call_id, (name, arguments) in calls.items()
        if name == "get_cached_result" and arguments["cache_id"] == read_id and TARGET in arguments.get("query", "")
    ]
    assert searches, f"The agent never searched the truncated read_file result: {calls}"
    assert searches[0].get("kind") == "text", searches[0]
    [hit] = searches[0]["matches"]
    assert hit["start_char"] == text.index(TARGET)
    assert hit["snippet"].startswith(f"{TARGET} | bin {expected} ")
    assert searches[0]["total_matches"] == 1
