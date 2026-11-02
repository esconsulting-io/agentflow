"""A parent-scoped worker holds its own background-only tools, and only in background runs.

``DefaultSubAgent`` inherits its parent's plain-tool scope. ``message_parent``
(``requires_background_run``) never comes from that scope: the worker's own
assignment row grants it, the dispatch recheck authorizes it against the
worker's own agent id, and it is offered only in a background run. Real agents
on a disposable tenant; the model provider is the scripted endpoint of
``background_children``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
import pytest_asyncio

from framework.batch.job_store import sub_agent_async_job_id
from tests.integration.tools.background_children import (
    BackgroundChildren,
    ProviderCall,
    ToolUse,
    background_children,
)

pytestmark = [pytest.mark.integration, pytest.mark.sub_agents]


@pytest_asyncio.fixture
async def children(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[..., Any]]:
    async with background_children(monkeypatch) as start:
        yield start


async def _set_assignment(harness: BackgroundChildren, agent: str, tool_name: str, *, active: bool) -> None:
    result = await harness.execute(
        """
        UPDATE agent_tools SET is_active = :active
        WHERE agent_id = :agent_id AND tool_id = (SELECT id FROM tools WHERE name = :tool_name)
        """,
        {"active": active, "agent_id": harness.agent_ids[agent], "tool_name": tool_name},
    )
    assert result.rowcount == 1


def _worker_script(*, blocking_marker: str = "BLOCKING", background_marker: str = "BACKGROUND") -> Any:
    def script(call: ProviderCall) -> list[Any]:
        results = call.last_tool_results()
        if call.agent == "MainAgent":
            if results or "START" not in call.last_user_text():
                return ["noted"]
            return [
                ToolUse("DefaultSubAgent", {"message": f"{background_marker}: report in", "blocking": False}),
                ToolUse("DefaultSubAgent", {"message": f"{blocking_marker}: do the quick part", "blocking": True}),
                ToolUse("ResearchAgent", {"message": f"{blocking_marker}: quick lookup", "blocking": True}),
            ]
        if results or call.follows_own_reply:
            return ["finished"]
        if call.agent == "DefaultSubAgent" and background_marker in call.last_user_text():
            return [ToolUse("message_parent", {"message": "Worker checking in."})]
        return ["finished"]

    return script


async def _child_call_id(harness: BackgroundChildren, task_id: str) -> str:
    (call_id,) = [
        part.call_id
        for part in await harness.parts()
        if part.part_type == "sub_agent_request"
        and part.call_id is not None
        and sub_agent_async_job_id(harness.conversation_id, part.call_id) == task_id
    ]
    return call_id


def _requests(harness: BackgroundChildren, agent: str, marker: str) -> list[ProviderCall]:
    return [call for call in harness.provider.calls if call.agent == agent and marker in call.all_text()]


async def test_a_background_default_sub_agent_messages_its_parent_through_its_own_assignment(children) -> None:
    """Fails when the worker lacks message_parent, when blocking or root runs are offered it, or when a parent's
    missing tool leaks into the worker from the worker's own rows."""
    harness: BackgroundChildren = await children(_worker_script())
    await _set_assignment(harness, "MainAgent", "recall_memory", active=False)
    await harness.root_turn("START")
    (task_id,) = await harness.background_task_ids("DefaultSubAgent")
    await harness.wait_for_status(task_id, {"completed"})

    (background_first, *_rest) = _requests(harness, "DefaultSubAgent", "BACKGROUND")
    assert "message_parent" in background_first.tool_names
    assert "recall_memory" not in background_first.tool_names
    assert "ask_question" not in background_first.tool_names
    for agent in ("DefaultSubAgent", "ResearchAgent"):
        for call in _requests(harness, agent, "BLOCKING"):
            assert "message_parent" not in call.tool_names, agent
    for call in harness.provider.calls:
        if call.agent == "MainAgent":
            assert "message_parent" not in call.tool_names

    child_call_id = await _child_call_id(harness, task_id)
    parts = await harness.parts()
    (response,) = [
        part
        for part in parts
        if part.part_type == "tool_response"
        and part.tool_name == "message_parent"
        and part.parent_call_id == child_call_id
    ]
    assert response.status == "completed", response.error_info
    assert response.output_data == {
        "sent": True,
        "task_id": task_id,
        "mode": "send",
        "note": "Message sent to the parent agent; continue your work.",
    }
    harness.assert_clean()


async def test_a_deactivated_own_assignment_is_refused_at_dispatch(children) -> None:
    """Fails when the worker's message_parent is authorized against the parent's rows instead of its own."""
    harness: BackgroundChildren = await children(_worker_script())

    async def deactivate_on_first_worker_call(call: ProviderCall) -> None:
        if call.agent == "DefaultSubAgent" and "BACKGROUND" in call.last_user_text():
            await _set_assignment(harness, "DefaultSubAgent", "message_parent", active=False)

    harness.provider.before_reply = deactivate_on_first_worker_call
    await harness.root_turn("START")
    (task_id,) = await harness.background_task_ids("DefaultSubAgent")
    job = await harness.wait_for_status(task_id, {"completed", "failed"})

    assert job["status"] == "failed"
    assert "AgentToolAuthorityError" in str(job["error"])
    assert "We couldn't complete your request. Please try again." in str(job["error"])
    child_call_id = await _child_call_id(harness, task_id)
    scope = [part for part in await harness.parts() if part.parent_call_id == child_call_id]
    assert [(part.part_type, part.tool_name) for part in scope] == [("user", None)]
    harness.assert_clean()
