"""Live wire proof of which reasoning each agent turn sends.

Rules under test:
1. The chat request's reasoning (the composer effort) applies only to the agent the user chats with —
   MainAgent, or a sub-agent selected as the chat agent — and never to its delegated children.
2. Every other agent turn uses the agent's saved reasoning.
3. With neither, the turn uses the effective model's catalog ``default_effort``; a model without reasoning
   controls sends none. A saved ``disabled`` or ``omitted`` stays an opt-out.

Needs an isolated local AgentFlow server (``AGENTFLOW_E2E_BASE_URL``, localhost only, ``DEV_AUTH_BYPASS=true``)
whose OpenAI, Anthropic and xAI base URLs point at ``reasoning_capture_proxy.py provider`` instances and
whose Datadog agent URL points at ``reasoning_capture_proxy.py trace``, all writing to
``AGENTFLOW_E2E_CAPTURE_DIR``; ``AGENTFLOW_E2E_SERVER_LOG`` is the server's JSON log.
Server env for spans: ``DD_TRACE_ENABLED=true DD_TRACE_API_VERSION=v0.4
DD_LLMOBS_ENABLED=true DD_LLMOBS_OVERRIDE_ORIGIN=<trace sink URL> DD_PATCH_MODULES=openai_agents:false``; goals need
``GOAL_FEATURE_TENANT_ALLOWLIST=<tenant>``. Wire assertions read the captured provider request bodies; each agent's
OpenAI turns are identified by the ``prompt_cache_key`` AgentFlow derives from the agent name.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
import json
import os
from pathlib import Path
import time
from typing import Any
from urllib.parse import urlsplit
import uuid

import httpx
import pytest
import pytest_asyncio

from framework.llm._prompt_cache import _prompt_cache_key_part

pytestmark = [pytest.mark.e2e, pytest.mark.real_api, pytest.mark.live]

_TURN_TIMEOUT_SECONDS = 300.0
_CHILD_MODEL = "openai/gpt-5.4-mini"


@dataclass(frozen=True)
class Capture:
    directory: Path
    offsets: dict[str, int]

    def records(self, name: str) -> list[dict[str, Any]]:
        path = self.directory / f"{name}.jsonl"
        if not path.exists():
            return []
        with path.open() as handle:
            handle.seek(self.offsets.get(name, 0))
            return [json.loads(line) for line in handle if line.strip()]

    def agent_turns(self, agent_name: str, model: str) -> list[dict[str, Any]]:
        """Streamed OpenAI Responses requests one agent's turns sent on ``model``."""
        key_suffix = f":{_prompt_cache_key_part(model.rsplit('/', 1)[-1], fallback='model', max_len=18)}:"
        key_suffix += _prompt_cache_key_part(agent_name, fallback="agent", max_len=14)
        return [
            record["body"]
            for record in self.records("openai")
            if record["path"].endswith("/responses")
            and record["body"].get("stream") is True
            and str(record["body"].get("prompt_cache_key", "")).endswith(key_suffix)
        ]

    def spans(self, name: str) -> list[dict[str, Any]]:
        return [span for span in self.records("spans") if span["name"] == name]


def _capture_dir() -> Path:
    return Path(os.environ["AGENTFLOW_E2E_CAPTURE_DIR"])


def _mark() -> Capture:
    directory = _capture_dir()
    names = ("openai", "anthropic", "xai", "spans", "llmobs")
    offsets = {
        name: (directory / f"{name}.jsonl").stat().st_size for name in names if (directory / f"{name}.jsonl").exists()
    }
    return Capture(directory=directory, offsets=offsets)


@pytest_asyncio.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    url = os.environ["AGENTFLOW_E2E_BASE_URL"]
    assert urlsplit(url).hostname in {"localhost", "127.0.0.1"}, "Use an isolated local server, never a shared tenant"
    async with httpx.AsyncClient(
        base_url=f"{url.rstrip('/')}/api/v1",
        timeout=httpx.Timeout(_TURN_TIMEOUT_SECONDS, connect=10.0),
    ) as live_client:
        yield live_client


async def _agent_ids(client: httpx.AsyncClient) -> dict[str, str]:
    response = await client.get("/agents")
    assert response.status_code == 200, response.text
    return {row["name"]: row["id"] for row in response.json()}


@pytest_asyncio.fixture
async def main_id(client: httpx.AsyncClient) -> str:
    return (await _agent_ids(client))["MainAgent"]


@pytest_asyncio.fixture
async def created(client: httpx.AsyncClient) -> AsyncIterator[list[tuple[str, str]]]:
    """(parent_id, agent_id) of every disposable sub-agent, deleted children first."""
    rows: list[tuple[str, str]] = []
    yield rows
    for parent, agent in reversed(rows):
        response = await client.delete(f"/agent/{parent}/subagents/{agent}")
        assert response.status_code == 204, response.text


async def _sub_agent(
    client: httpx.AsyncClient,
    created: list[tuple[str, str]],
    parent: str,
    *,
    role: str,
    reasoning: dict[str, Any] | None = None,
) -> str:
    """Create a tool-less custom sub-agent; its 10-char name keeps the prompt-cache key unique."""
    name = f"R{role[:3].title()}{uuid.uuid4().hex[:6]}"
    # Temperature 0.0, as bundled sub-agents configure it: outside gpt-5.4-mini's fixed 1.0.
    llm_config: dict[str, Any] = {"model": _CHILD_MODEL, "temperature": 0.0, "max_tokens": 2000}
    if reasoning is not None:
        llm_config["reasoning"] = reasoning
    response = await client.post(
        f"/agent/{parent}/subagents",
        json={
            "name": name,
            "description": f"Echo helper ({role}). Replies with the code word it is given.",
            "tool_ids": [],
            "kb_ids": [],
            "skill_ids": [],
            "artifact_ids": [],
            "guardrail_ids": [],
            "block_ids": [],
            "llm_config": llm_config,
        },
    )
    assert response.status_code == 201, response.text
    agent_id = response.json()["id"]
    created.append((parent, agent_id))
    return name


async def _chat(
    client: httpx.AsyncClient,
    agent_id: str,
    message: str,
    *,
    reasoning: dict[str, Any] | None = None,
    model: str | None = None,
) -> str:
    """One SPA-shaped chat turn; ``reasoning``/``model`` only when the composer override is active."""
    body: dict[str, Any] = {
        "message": message,
        "message_id": f"e2e_{uuid.uuid4().hex[:12]}",
        "stream": True,
        "verbose": True,
        "origin_type": "user_chat",
        "client_timezone": "UTC",
        "automated": False,
    }
    if reasoning is not None:
        body["reasoning"] = reasoning
    if model is not None:
        body["model"] = model
    conversation_id: str | None = None
    succeeded = False
    async with client.stream("POST", f"/agent/{agent_id}/chat", json=body) as response:
        assert response.status_code == 200, (await response.aread()).decode()[:500]
        async for line in response.aiter_lines():
            if not line.startswith("data: "):
                continue
            event = json.loads(line[6:])
            if event.get("type") == "stream_accepted":
                conversation_id = event["content"]["conversation_id"]
            elif event.get("type") == "end" and event.get("parent_call_id") is None:
                succeeded = True
    assert succeeded and conversation_id is not None
    return conversation_id


async def _usage(
    client: httpx.AsyncClient, conversation_id: str, agent_names: set[str], *, call_id_prefix: str = ""
) -> list[dict[str, Any]]:
    """Agent-turn usage events of one conversation, waiting until each named agent has one with ``call_id_prefix``."""
    deadline = time.monotonic() + 120
    while True:
        response = await client.get("/admin/usage/events", params={"range": "7d", "limit": 500})
        assert response.status_code == 200, response.text
        events = [
            event
            for event in response.json()["events"]
            if event["conversation_id"] == conversation_id
            and event["agent_name"] in agent_names
            and event["metadata"].get("operation") == "responses_api"
        ]
        counts = {
            name: sum(event["agent_name"] == name and event["call_id"].startswith(call_id_prefix) for event in events)
            for name in agent_names
        }
        if all(counts.values()):
            return events
        assert time.monotonic() < deadline, f"usage events never arrived: {counts}"
        await asyncio.sleep(3)


def _efforts(turns: list[dict[str, Any]]) -> list[Any]:
    return [turn.get("reasoning", {}).get("effort") if "reasoning" in turn else None for turn in turns]


def _delegate(*names: str, background: bool = False) -> str:
    mode = "with blocking=false so it runs in the background" if background else "and wait for its answer"
    calls = "; ".join(f"call the {name} tool with the query 'Reply with the code word kiwi'" for name in names)
    return (
        f"This is a delegation test. You must make these tool calls before answering: {calls} {mode}. "
        "Do not ask questions and do not answer without calling them. Then reply with just the word done."
    )


async def test_default_turn_sends_the_catalog_effort_to_primary_and_child(client, main_id, created) -> None:
    """Fails when an agent turn without request or saved reasoning stops sending its model's default effort."""
    child = await _sub_agent(client, created, main_id, role="default")
    capture = _mark()

    conversation_id = await _chat(client, main_id, _delegate(child))

    main_turns = capture.agent_turns("MainAgent", "openai/gpt-5.4")
    child_turns = capture.agent_turns(child, _CHILD_MODEL)
    assert main_turns and child_turns
    assert set(_efforts(main_turns + child_turns)) == {"low"}
    events = await _usage(client, conversation_id, {"MainAgent", child})
    assert {(event["metadata"]["reasoning_mode"], event["metadata"]["reasoning_effort"]) for event in events} == {
        ("enabled", "low")
    }
    assert all(isinstance(event["reasoning_tokens"], int) for event in events)
    await asyncio.sleep(5)
    response_spans = [span for span in capture.spans("llm.response") if span["meta"].get("llm.model") == _CHILD_MODEL]
    assert response_spans
    assert all(span["meta"]["llm.reasoning_mode"] == "enabled" for span in response_spans)
    assert all(span["meta"]["llm.reasoning_effort"] == "low" for span in response_spans)
    assert all("llm.reasoning_tokens" in span["metrics"] for span in response_spans)
    llmobs = [span for span in capture.records("llmobs") if span["name"] == "llm"]
    assert any(span["meta"]["metadata"].get("reasoning_mode") == "enabled" for span in llmobs)
    assert all("reasoning_tokens" in span["metrics"] for span in llmobs)


def test_dropped_temperature_is_logged() -> None:
    """Fails when a configured temperature the model cannot take is dropped without a structured warning.

    Reads the server's JSON log (``AGENTFLOW_E2E_SERVER_LOG``); run after a turn that delegated to a child.
    The warning is logged once per model and value per process.
    """
    warnings = [
        json.loads(line)
        for line in Path(os.environ["AGENTFLOW_E2E_SERVER_LOG"]).read_text().splitlines()
        if '"llm.temperature_dropped"' in line
    ]
    assert {
        (entry["data"]["model"], entry["data"]["configured_temperature"], entry["data"]["dispatched_temperature"])
        for entry in warnings
    } >= {(_CHILD_MODEL, 0.0, 1.0)}


@pytest.mark.parametrize(
    ("composer", "primary_effort"),
    [({"mode": "effort", "effort": "medium"}, "medium"), ({"mode": "disabled"}, "none")],
)
async def test_composer_reasoning_applies_to_the_primary_agent_only(
    client, main_id, created, composer, primary_effort
) -> None:
    """Fails when the composer effort stops reaching MainAgent or starts reaching its children."""
    child = await _sub_agent(client, created, main_id, role="plain")
    capture = _mark()

    await _chat(client, main_id, _delegate(child), reasoning=composer)

    assert set(_efforts(capture.agent_turns("MainAgent", "openai/gpt-5.4"))) == {primary_effort}
    assert set(_efforts(capture.agent_turns(child, _CHILD_MODEL))) == {"low"}


async def test_saved_child_reasoning_wins_and_opt_outs_hold(client, main_id, created) -> None:
    """Fails when a sub-agent's saved effort, disabled or omitted is replaced by a default or the composer."""
    medium = await _sub_agent(client, created, main_id, role="medium", reasoning={"mode": "effort", "effort": "medium"})
    disabled = await _sub_agent(client, created, main_id, role="off", reasoning={"mode": "disabled"})
    omitted = await _sub_agent(client, created, main_id, role="omit", reasoning={"mode": "omitted"})
    capture = _mark()

    await _chat(client, main_id, _delegate(medium, disabled, omitted), reasoning={"mode": "effort", "effort": "high"})

    assert set(_efforts(capture.agent_turns("MainAgent", "openai/gpt-5.4"))) == {"high"}
    assert set(_efforts(capture.agent_turns(medium, _CHILD_MODEL))) == {"medium"}
    assert set(_efforts(capture.agent_turns(disabled, _CHILD_MODEL))) == {"none"}
    omitted_turns = capture.agent_turns(omitted, _CHILD_MODEL)
    assert omitted_turns and all("reasoning" not in turn for turn in omitted_turns)


async def test_sub_agent_selected_as_chat_agent_owns_the_composer_effort(client, main_id, created) -> None:
    """Fails when a sub-agent chatted with directly loses the composer effort, or passes it to its own child."""
    primary = await _sub_agent(client, created, main_id, role="primary")
    primary_id = created[-1][1]
    grandchild = await _sub_agent(client, created, primary_id, role="grand")
    capture = _mark()

    await _chat(client, primary_id, _delegate(grandchild), reasoning={"mode": "effort", "effort": "medium"})

    assert set(_efforts(capture.agent_turns(primary, _CHILD_MODEL))) == {"medium"}
    assert set(_efforts(capture.agent_turns(grandchild, _CHILD_MODEL))) == {"low"}


async def test_inherited_composer_model_uses_that_models_default(client, main_id, created) -> None:
    """Fails when a composer-picked model inherited by a child keeps the parent model's reasoning or errors."""
    child = await _sub_agent(client, created, main_id, role="inherit")
    capture = _mark()

    await _chat(client, main_id, _delegate(child), model="anthropic/claude-sonnet-4-6")

    anthropic_turns = [record["body"] for record in capture.records("anthropic")]
    child_turns = [turn for turn in anthropic_turns if not any(tool["name"] == child for tool in turn.get("tools", []))]
    assert child_turns and len(anthropic_turns) > len(child_turns)
    for turn in anthropic_turns:
        assert turn["thinking"] == {"type": "adaptive"}
        assert turn["output_config"]["effort"] == "low"

    capture = _mark()
    await _chat(client, main_id, _delegate(child), model="xai/grok-4-1-fast-non-reasoning")
    xai_turns = capture.records("xai")
    assert len(xai_turns) >= 2
    for record in xai_turns:
        assert record["status"] == 200
        assert "reasoning" not in record["body"] and "reasoning_effort" not in record["body"]


async def test_background_child_and_follow_up_send_the_catalog_effort(client, main_id, created) -> None:
    """Fails when a non-blocking child or the parent's background follow-up turn runs without reasoning."""
    child = await _sub_agent(client, created, main_id, role="bg")
    capture = _mark()

    conversation_id = await _chat(client, main_id, _delegate(child, background=True))
    await _usage(client, conversation_id, {"MainAgent"}, call_id_prefix="agent_bg_follow_up_")
    await _usage(client, conversation_id, {child})

    assert set(_efforts(capture.agent_turns("MainAgent", "openai/gpt-5.4"))) == {"low"}
    assert set(_efforts(capture.agent_turns(child, _CHILD_MODEL))) == {"low"}


async def test_system_agent_reasoning_is_editable_and_nothing_else_is(client, main_id) -> None:
    """Fails when a reasoning-only edit on a system agent is refused or ignored, or a model edit is accepted."""
    research_id = (await _agent_ids(client))["ResearchAgent"]

    response = await client.patch(f"/agent/{main_id}/config", json={"llm_config": {"model": "openai/gpt-5.4-mini"}})
    assert response.status_code == 403
    assert "code-owned keys cannot be edited: model" in response.json()["detail"]
    response = await client.patch(
        f"/agent/{main_id}/subagents/{research_id}", json={"llm_config": {"temperature": 0.7}}
    )
    assert response.status_code == 403
    response = await client.patch(
        f"/agent/{main_id}/subagents/{research_id}", json={"llm_config": {"reasoning": {"mode": "disabled"}}}
    )
    assert response.status_code == 200, response.text

    response = await client.patch(
        f"/agent/{main_id}/config", json={"llm_config": {"reasoning": {"mode": "effort", "effort": "medium"}}}
    )
    assert response.status_code == 200, response.text
    try:
        capture = _mark()
        await _chat(client, main_id, "Reply with just the word ready.")
        assert set(_efforts(capture.agent_turns("MainAgent", "openai/gpt-5.4"))) == {"medium"}
    finally:
        for path, payload in (
            (f"/agent/{main_id}/config", {"llm_config": {"reasoning": None}}),
            (f"/agent/{main_id}/subagents/{research_id}", {"llm_config": {"reasoning": None}}),
        ):
            response = await client.patch(path, json=payload)
            assert response.status_code == 200, response.text
    agents = {row["name"]: row for row in (await client.get("/agents")).json()}
    assert "reasoning" not in agents["MainAgent"]["llm_config"]
    assert "reasoning" not in agents["ResearchAgent"]["llm_config"]


async def test_goal_start_follow_up_sends_the_catalog_effort(client, main_id) -> None:
    """Fails when the goal-start root follow-up turn runs without reasoning."""
    response = await client.post("/conversations", json={"agent_id": main_id, "origin_type": "user_chat"})
    assert response.status_code == 200, response.text
    conversation_id = response.json()["conversation"]["id"]
    capture = _mark()

    response = await client.post(
        f"/conversations/{conversation_id}/goal",
        json={"objective": "Write a one-sentence haiku about the sea and report that it is done."},
    )
    assert response.status_code == 201, response.text
    await _usage(client, conversation_id, {"MainAgent"})

    assert set(_efforts(capture.agent_turns("MainAgent", "openai/gpt-5.4"))) == {"low"}
    response = await client.post(f"/conversations/{conversation_id}/goal/cancel")
    assert response.status_code == 200, response.text
