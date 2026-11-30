"""Explicit run selections constrain inherited workers, including durable background dispatches."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import json
import os
from typing import Any

import pytest
import pytest_asyncio

from config import settings as config_settings
from framework.agents.agent_factory import AgentFactory
from framework.agents.configuration_service import AgentConfigurationService
from framework.bootstrap.agent_control_defaults import converge_agent_control_approvals
from framework.utils import redis_pool
from framework.workers.outbox_worker import poll_tenant
from tests.integration.tools.background_children import BackgroundChildren, ProviderCall, ToolUse, background_children

pytestmark = [pytest.mark.integration]


@pytest_asyncio.fixture
async def children(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[..., Any]]:
    async with background_children(monkeypatch) as start:
        yield start


@pytest.mark.parametrize("inherited_tools", [None, ["get_cached_result"], []])
async def test_explicit_selection_survives_blocking_and_background_delegation(children, inherited_tools) -> None:
    """Neither an offered schema nor a hallucinated call may widen an inherited worker's selected tools.

    An independently configured specialist keeps its own catalog. Omitting the parent selection preserves normal
    inheritance. Selecting only delegation tools removes all inherited callables; a background worker still holds
    its own context-limited event wait, independently authorized against its own assignments.
    """

    def script(call: ProviderCall) -> list[Any]:
        if call.agent == "MainAgent":
            if call.last_tool_results() or "START" not in call.last_user_text():
                return ["noted"]
            return [
                ToolUse("DefaultSubAgent", {"message": "BACKGROUND worker", "blocking": False}),
                ToolUse("DefaultSubAgent", {"message": "BLOCKING worker", "blocking": True}),
                ToolUse("ResearchAgent", {"message": "INDEPENDENT specialist", "blocking": True}),
            ]
        if call.agent == "DefaultSubAgent" and inherited_tools and not call.last_tool_results():
            return [ToolUse("write_file", {"filename": "forbidden.txt", "content": "Outside this run's allowed tools"})]
        return ["finished"]

    harness: BackgroundChildren = await children(script)
    selected_tools = ["DefaultSubAgent", "ResearchAgent", *inherited_tools] if inherited_tools is not None else None
    await harness.root_turn("START", selected_tools=selected_tools)
    (task_id,) = await harness.background_task_ids("DefaultSubAgent")
    await harness.wait_for_status(task_id, {"completed"})

    worker_calls = [call for call in harness.provider.calls if call.agent == "DefaultSubAgent"]
    for marker in ("BLOCKING", "BACKGROUND"):
        (first, *_rest) = [call for call in worker_calls if marker in call.all_text()]
        if inherited_tools is None:
            assert {"write_file", "message_agent"} <= first.tool_names
        else:
            own_background_tools = {"wait_for_event"} if marker == "BACKGROUND" else set()
            assert first.tool_names == frozenset(inherited_tools) | own_background_tools
    (specialist, *_rest) = [call for call in harness.provider.calls if call.agent == "ResearchAgent"]
    assert {"write_wiki", "message_agent"} <= specialist.tool_names

    if inherited_tools:
        rejected = [
            call.last_tool_results()["write_file"] for call in worker_calls if "write_file" in call.last_tool_results()
        ]
        assert len(rejected) == 2
        for result in rejected:
            assert "not available in this execution scope" in result
        assert not [part for part in await harness.parts() if part.tool_name == "write_file"]
    harness.assert_clean()


async def test_inherited_worker_keeps_its_own_coordination_approval(children) -> None:
    """A parent with no messaging approval cannot erase the worker's stricter saved parent-message policy."""
    harness: BackgroundChildren = await children(lambda _call: ["No provider call needed."])
    await harness.execute(
        """UPDATE agent_tools SET config=jsonb_build_object('require_approval',true,'approval_timeout',90)
        WHERE agent_id=:agent_id AND tool_id=(SELECT id FROM tools WHERE name='message_parent')""",
        {"agent_id": harness.agent_ids["DefaultSubAgent"]},
    )
    await converge_agent_control_approvals()
    parent = await AgentFactory.create_from_db(harness.agent_ids["MainAgent"])
    worker = parent.sub_agents["DefaultSubAgent"]
    assert parent.tool_manager.get_effective_approval_config("message_agent") is None
    approval = worker.tool_manager.get_effective_approval_config("message_agent")
    assert approval is not None and approval.enabled is True and approval.timeout_seconds == 90


async def test_inherited_worker_controls_its_own_nested_background_task(children, monkeypatch) -> None:
    """Progress, Stop and parent messaging use the executing manager's grants and exact owned child task."""
    gate = asyncio.Event()
    nested_id = ""
    # Nested Stop must prove distributed inactivity before the manager finishes; other Stop tests own outage behavior.
    monkeypatch.setattr(
        config_settings,
        "REDIS_URL",
        os.environ.get("PROVIDER_ACCOUNTING_TEST_REDIS_URL", "redis://127.0.0.1:6379/15"),
    )
    redis_pool.reset_shared_redis()

    async def script(call: ProviderCall) -> list[Any]:
        nonlocal nested_id
        results = call.last_tool_results()
        if call.agent == "MainAgent":
            if "START" in call.last_user_text() and not results:
                return [ToolUse("DefaultSubAgent", {"message": "Manage a nested worker", "blocking": False})]
            return ["noted"]
        if call.agent == "ResearchAgent":
            await gate.wait()
            return ["Research finished"]
        if "ResearchAgent" in results:
            delegated = json.loads(results["ResearchAgent"])
            assert "task_id" in delegated, delegated
            nested_id = delegated["task_id"]
            return [ToolUse("get_agent_progress", {"task_id": nested_id})]
        if "get_agent_progress" in results:
            return [ToolUse("stop_agent", {"task_id": nested_id})]
        if "stop_agent" in results:
            return [ToolUse("message_agent", {"recipient": {"type": "parent"}, "message": "The worker is stopped."})]
        if "message_agent" in results or call.follows_own_reply:
            return ["finished"]
        return (
            ["finished"]
            if nested_id
            else [ToolUse("ResearchAgent", {"message": "Hold until canceled", "blocking": False})]
        )

    harness: BackgroundChildren = await children(script)
    await AgentConfigurationService.unassign_sub_agent(
        harness.agent_ids["ResearchAgent"], harness.agent_ids["DefaultSubAgent"]
    )
    await AgentConfigurationService.assign_sub_agent(
        harness.agent_ids["DefaultSubAgent"], harness.agent_ids["ResearchAgent"]
    )

    async def deliver_notices() -> None:
        while True:
            await poll_tenant(harness.tenant)
            await asyncio.sleep(0.2)

    # Cancellation commits its notice to the outbox; production drains it independently of the batch worker.
    outbox_worker = asyncio.create_task(deliver_notices())
    try:
        await harness.root_turn("START")
        (manager_id,) = await harness.background_task_ids("DefaultSubAgent")
        manager_call_id = await harness.call_id_of(manager_id)
        await harness.wait_for(
            lambda parts: any(
                part.part_type == "tool_response"
                and part.tool_name == "message_agent"
                and part.parent_call_id == manager_call_id
                for part in parts
            ),
            "the manager's control calls and parent report",
        )
        (child_id,) = await harness.background_task_ids("ResearchAgent")
        manager = (await harness.job(manager_id))["metadata"]["config"]
        child = (await harness.job(child_id))["metadata"]["config"]
        assert child_id == nested_id
        assert manager["agent_id"] == harness.agent_ids["MainAgent"]
        assert child["agent_id"] == harness.agent_ids["DefaultSubAgent"]
        controls = {
            part.tool_name: part
            for part in await harness.parts()
            if part.part_type == "tool_response" and part.parent_call_id == manager["tool_call_id"]
        }
        for name in ("get_agent_progress", "stop_agent", "message_agent"):
            assert controls[name].status == "completed", controls[name].output_data
        assert controls["get_agent_progress"].output_data["task_id"] == child_id
        assert controls["stop_agent"].output_data["stopped"] is True
        assert controls["message_agent"].output_data["sent"] is True
        await harness.wait_for_status(manager_id, {"completed"})
        await harness.wait_for_status(child_id, {"cancelled"})
        assert (await harness.execute("SELECT COUNT(*) FROM goal_runs")).scalar_one() == 0
        harness.assert_clean()
    finally:
        gate.set()
        outbox_worker.cancel()
        await asyncio.gather(outbox_worker, return_exceptions=True)
        await redis_pool.close_shared_redis()
