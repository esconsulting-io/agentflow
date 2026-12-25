"""Reasoning on the Slack and workflow-automation entry points, and the budget-model fallback.

Runs the real application in-process (lifespan, tenant bootstrap, workers) against the
disposable local stack the agent-turn reasoning E2E suite uses, with real LLM providers
behind ``tests/e2e/agents/reasoning_capture_proxy.py``. Assertions read the captured provider
request bodies, the same evidence as ``tests/e2e/agents/test_agent_turn_reasoning_e2e.py``.

- Slack: a real Slack ``message.im`` event goes through ``normalize_slack_event`` and
  ``build_runtime_request`` into ``AgentFlowChannelRuntimeService.stream_turn``, the runtime the Slack
  turn handler builds. Slack installation lookup and reply posting (Slack Web API I/O) are not run.
- Automation: the exact request body the API's journey Agent Request node posts
  (``origin_type="workflow_chat"``, ``automated``, ``stream=false``, an ``automation_context`` prompt
  block) through the chat endpoint.

Environment: the E2E stack's server env (``DATABASE_URL``, ``REDIS_URL``, ``DEV_TENANT_NAME`` of a
provisioned tenant, provider base URLs pointing at the capture proxies) plus
``AGENTFLOW_E2E_CAPTURE_DIR``. The test process ignores ``DEV_AUTH_BYPASS`` from the environment, so the
``client`` fixture turns the bypass on through the ``dev_auth_bypass`` fixture. No other AgentFlow server may
run on the same tenant.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import json
import logging
import os
from pathlib import Path
import time
from typing import Any
import uuid

import httpx
import pytest
import pytest_asyncio

from agentflow_core.llm._prompt_cache import _prompt_cache_key_part

pytestmark = [
    pytest.mark.integration,
    pytest.mark.real_api,
    pytest.mark.live,
]

_MAIN_MODEL = "openai/gpt-5.4"
_BUDGET_MODEL = "anthropic/claude-haiku-4-5-20251001"


class _Capture:
    def __init__(self) -> None:
        self.directory = Path(os.environ["AGENTFLOW_E2E_CAPTURE_DIR"])
        self.offsets = {
            name: (self.directory / f"{name}.jsonl").stat().st_size
            for name in ("openai", "anthropic")
            if (self.directory / f"{name}.jsonl").exists()
        }

    def records(self, name: str) -> list[dict[str, Any]]:
        path = self.directory / f"{name}.jsonl"
        if not path.exists():
            return []
        with path.open() as handle:
            handle.seek(self.offsets.get(name, 0))
            return [json.loads(line) for line in handle if line.strip()]

    def main_agent_turns(self) -> list[dict[str, Any]]:
        """MainAgent's gpt-5.4 Responses requests; helper calls in its context run on other models."""
        suffix = f":{_prompt_cache_key_part('gpt-5.4', fallback='model', max_len=18)}:mainagent"
        return [
            record["body"]
            for record in self.records("openai")
            if record["path"].endswith("/responses")
            and str(record["body"].get("prompt_cache_key", "")).endswith(suffix)
        ]


async def _settled(read: Callable[[], list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Wait for a non-streamed turn's provider requests: present, then unchanged for a few seconds."""
    deadline = time.monotonic() + 180
    previous: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        current = read()
        if current and len(current) == len(previous):
            return current
        previous = current
        await asyncio.sleep(5)
    raise AssertionError("the turn never reached the provider")


def _efforts(turns: list[dict[str, Any]]) -> set[Any]:
    return {turn["reasoning"]["effort"] if "reasoning" in turn else None for turn in turns}


@pytest_asyncio.fixture
async def asgi_lifespan_client(dev_auth_bypass) -> AsyncIterator[httpx.AsyncClient]:
    assert os.environ.get("AGENTFLOW_E2E_CAPTURE_DIR"), "Run against the isolated E2E stack env"
    from agentflow_core.app.asgi import app

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://agentflow/api/v1", timeout=300) as live:
            yield live


async def _main_agent_id(asgi_lifespan_client: httpx.AsyncClient) -> str:
    response = await asgi_lifespan_client.get("/agents")
    assert response.status_code == 200, response.text
    return next(row["id"] for row in response.json() if row["name"] == "MainAgent")


async def _set_main_reasoning(
    asgi_lifespan_client: httpx.AsyncClient, main_id: str, reasoning: dict[str, Any] | None
) -> None:
    response = await asgi_lifespan_client.patch(f"/agents/{main_id}", json={"llm_config": {"reasoning": reasoning}})
    assert response.status_code == 200, response.text


async def _slack_turn(text: str) -> None:
    from agentflow_core.app.channel_runtime import AgentFlowChannelRuntimeService
    from agentflow_core.app.middleware.auth.dependencies import _get_dev_user
    from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
    from agentflow_core.slack.agent_bridge import build_runtime_request
    from agentflow_core.slack.events import normalize_slack_event

    principal = await _get_dev_user(None)
    ts = f"1737678{uuid.uuid4().int % 1000:03d}.{uuid.uuid4().int % 1_000_000:06d}"
    turn = normalize_slack_event(
        {
            "type": "event_callback",
            "team_id": "TATR",
            "event_id": f"Ev{uuid.uuid4().hex[:10]}",
            "event": {
                "type": "message",
                "channel_type": "im",
                "channel": "DATR",
                "user": "UATR",
                "text": text,
                "ts": ts,
            },
        }
    )
    assert turn is not None
    runtime = AgentFlowChannelRuntimeService(
        bot_provider="slack-bot",
        budget_source_version="slack-workspace-access/v1",
        tenant_id=principal.tenant_name,
        principal_user_id=principal.identity.user_id,
        email=principal.email,
        name=principal.name,
    )
    events = [event async for event in runtime.stream_turn(build_runtime_request(turn, agent_ref=MAIN_AGENT_NAME))]
    assert any(event.get("type") == "end" and event.get("parent_call_id") is None for event in events), events[-3:]


async def _automation_turn(asgi_lifespan_client: httpx.AsyncClient, agent_id: str, message: str) -> dict[str, Any]:
    """The body ``agentflowChatNode.ts`` posts for an Agent Request node with no overrides."""
    correlation = uuid.uuid4().hex[:16]
    response = await asgi_lifespan_client.post(
        f"/agents/{agent_id}/chat",
        json={
            "message": message,
            "message_id": f"journey_{correlation}",
            "origin_type": "workflow_chat",
            "origin_id": f"journey-instance-{correlation}",
            "origin_metadata": {"journey_uuid": f"atr-{correlation}", "node_key": "ask"},
            "automated": True,
            "prompt_blocks": [
                {
                    "name": "automation_context",
                    "body": '<automation_context>\n  <workflow name="Reasoning check"/>\n</automation_context>',
                    "message": "user",
                    "type": "static",
                    "mode": "real_time",
                    "scope": "turn",
                    "tags": ["workflow_context"],
                    "enabled": True,
                }
            ],
            "stream": False,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_slack_turn_sends_the_catalog_default_and_a_saved_setting_wins(asgi_lifespan_client) -> None:
    """Fails when a Slack turn runs without reasoning, or ignores the agent's saved reasoning."""
    main_id = await _main_agent_id(asgi_lifespan_client)

    capture = _Capture()
    await _slack_turn("Reply with just the word ready.")
    assert _efforts(capture.main_agent_turns()) == {"low"}

    await _set_main_reasoning(asgi_lifespan_client, main_id, {"mode": "effort", "effort": "medium"})
    try:
        capture = _Capture()
        await _slack_turn("Reply with just the word steady.")
        assert _efforts(capture.main_agent_turns()) == {"medium"}
    finally:
        await _set_main_reasoning(asgi_lifespan_client, main_id, None)


async def test_automation_turn_sends_the_catalog_default_and_a_saved_setting_wins(asgi_lifespan_client) -> None:
    """Fails when a workflow Agent Request turn runs without reasoning, or ignores the saved reasoning."""
    main_id = await _main_agent_id(asgi_lifespan_client)

    capture = _Capture()
    await _automation_turn(asgi_lifespan_client, main_id, "Reply with just the word ready.")
    assert _efforts(await _settled(capture.main_agent_turns)) == {"low"}

    await _set_main_reasoning(asgi_lifespan_client, main_id, {"mode": "effort", "effort": "medium"})
    try:
        capture = _Capture()
        await _automation_turn(asgi_lifespan_client, main_id, "Reply with just the word steady.")
        assert _efforts(await _settled(capture.main_agent_turns)) == {"medium"}
    finally:
        await _set_main_reasoning(asgi_lifespan_client, main_id, None)


async def test_budget_model_without_room_for_thinking_sends_no_reasoning(asgi_lifespan_client, caplog) -> None:
    """Fails when the catalog default turns a small-``max_tokens`` budget-model turn into a rejected request."""
    response = await asgi_lifespan_client.post(
        "/agents",
        json={
            "name": f"RBud{uuid.uuid4().hex[:6]}",
            "description": "Echo helper on a budget-thinking model with a small output cap.",
            "tool_ids": [],
            "knowledge_base_ids": [],
            "skill_ids": [],
            "artifact_type_ids": [],
            "guardrail_ids": [],
            "prompt_block_ids": [],
            "llm_config": {"model": _BUDGET_MODEL, "temperature": 0.0, "max_tokens": 1000},
        },
    )
    assert response.status_code == 201, response.text
    agent_id = response.json()["id"]
    try:
        capture = _Capture()
        with caplog.at_level(logging.WARNING):
            result = await _automation_turn(asgi_lifespan_client, agent_id, "Reply with just the word ready.")
        assert result["conversation_id"]
        anthropic = await _settled(lambda: capture.records("anthropic"))
        for record in anthropic:
            assert record["status"] == 200, record["response_tail"][:500]
            assert record["body"]["max_tokens"] == 1000
            assert "thinking" not in record["body"]
        assert any(
            "llm.default_reasoning_skipped" in str(record.__dict__) and "max_tokens=1000" in record.getMessage()
            for record in caplog.records
        )
    finally:
        response = await asgi_lifespan_client.delete(f"/agents/{agent_id}")
        assert response.status_code == 204, response.text
