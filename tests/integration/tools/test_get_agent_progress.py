"""``get_agent_progress`` through ``Tool.run`` against real background children.

The digest is read from the child's persisted scope: these tests pin its exact
fields for every task state, that it never calls the model, and that its round
trips stay constant however long the child's transcript grows.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
import pytest_asyncio

from framework.services.conversation_service import ConversationService
from tests.integration.tools.background_children import (
    SETTLE_TIMEOUT_SECONDS,
    BackgroundChildren,
    ProviderCall,
    ProviderError,
    ToolUse,
    background_children,
)

pytestmark = [pytest.mark.integration, pytest.mark.sub_agents]

_QUESTION = "Which region should I cover first?"


@pytest_asyncio.fixture
async def children(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[..., Any]]:
    async with background_children(monkeypatch) as start:
        yield start


def _seconds(value: Any) -> str:
    assert isinstance(value, int) and value >= 0, value
    return "<seconds>"


def _shape(digest: dict[str, Any]) -> dict[str, Any]:
    """The digest with its wall-clock fields checked and replaced by a marker."""
    shaped = dict(digest)
    for key in ("running_for_seconds", "idle_seconds", "queued_for_seconds"):
        if key in shaped:
            shaped[key] = _seconds(shaped[key])
    if shaped.get("current_step") is not None:
        shaped["current_step"] = {
            **shaped["current_step"],
            "running_for_seconds": _seconds(shaped["current_step"]["running_for_seconds"]),
        }
    if "recent_activity" in shaped:
        shaped["recent_activity"] = [
            {**entry, "seconds": _seconds(entry["seconds"])} for entry in shaped["recent_activity"]
        ]
    return shaped


def _script(call: ProviderCall) -> list[Any]:
    """Root dispatches on START or FAIL; children ask the parent, or fail, and finish on an answer."""
    results = call.last_tool_results()
    if call.agent == "MainAgent":
        prompt = call.last_user_text()
        if results:
            return ["noted"]
        if "START" in prompt:
            return [ToolUse("ResearchAgent", {"message": "ASK: cover the regions.", "blocking": False})]
        if "FAIL" in prompt:
            return [ToolUse("ResearchAgent", {"message": "BREAK: this one fails.", "blocking": False})]
        return ["noted"]
    if "BREAK:" in call.all_text():
        return ProviderError("scripted provider rejection")
    if "message_agent" in results:
        return ["done: covered EMEA"]
    if call.follows_own_reply:
        return ["finished"]
    return [
        ToolUse(
            "message_agent",
            {"recipient": {"type": "parent"}, "message": _QUESTION},
        )
    ]


async def test_the_digest_reports_every_state_without_calling_the_model(children) -> None:
    """Fails when a running, queued, finished, failed or cancelled task's digest drifts from its contract, or
    when a progress check makes a model call."""
    release, model_started = asyncio.Event(), asyncio.Event()

    async def script(call: ProviderCall):
        if call.agent == "ResearchAgent" and "EMEA" in call.last_user_text():
            return ["done: covered EMEA"]
        if call.agent == "ResearchAgent" and "message_agent" in call.last_tool_results():
            model_started.set()
            await asyncio.wait_for(release.wait(), SETTLE_TIMEOUT_SECONDS)
            return ["A draft awaiting feedback."]
        return _script(call)

    harness: BackgroundChildren = await children(script)
    await harness.root_turn("START")
    (task_id,) = await harness.background_task_ids("ResearchAgent")
    child_call_id = await harness.call_id_of(task_id)
    await harness.wait_for(
        lambda parts: any(
            part.parent_call_id == child_call_id and part.extra_metadata.get("message_kind") == "child_agent_message"
            for part in parts
        ),
        "the child's question to the parent",
    )
    # The question also wakes the parent; let that turn's provider call land so the count below sees only
    # what the progress read itself would make.
    await harness.wait_for_parent_wake()

    await asyncio.wait_for(model_started.wait(), SETTLE_TIMEOUT_SECONDS)
    calls_before = len(harness.provider.calls)
    running = (await harness.run_tool("get_agent_progress", {"task_id": task_id}, harness.runtime())).ok()
    assert len(harness.provider.calls) == calls_before
    assert _shape(running) == {
        "task_id": task_id,
        "status": "running",
        "tool_name": "ResearchAgent",
        "running_for_seconds": "<seconds>",
        "idle_seconds": "<seconds>",
        "stale": False,
        "waiting_on": "model",
        "pending_parent_question": None,
        "current_step": {"kind": "model", "tool_name": None, "running_for_seconds": "<seconds>"},
        "tool_calls_completed": 1,
        "tool_calls_failed": 0,
        "recent_activity": [
            {"kind": "tool", "tool_name": "message_agent", "status": "completed", "seconds": "<seconds>"},
            {"kind": "text", "tool_name": None, "status": "completed", "seconds": "<seconds>"},
        ],
        "latest_message": _QUESTION,
        "content_trust": "sub_agent_output",
    }

    async with harness.parent_turn() as runtime:
        answered = await harness.run_tool(
            "message_agent", {"recipient": {"type": "task", "task_id": task_id}, "message": "EMEA"}, runtime
        )
    assert answered.ok()["sent"] is True
    release.set()
    await harness.wait_for_status(task_id, {"completed"})
    completed = (await harness.run_tool("get_agent_progress", {"task_id": task_id}, harness.runtime())).ok()
    assert completed == {
        "task_id": task_id,
        "status": "completed",
        "tool_name": "ResearchAgent",
        "note": "Its result arrives in a follow-up turn; do not poll for it.",
    }

    queued_id = await harness.queue_deferred_child()
    queued = (await harness.run_tool("get_agent_progress", {"task_id": queued_id}, harness.runtime())).ok()
    assert _shape(queued) == {
        "task_id": queued_id,
        "status": "queued",
        "tool_name": "ResearchAgent",
        "queued_for_seconds": "<seconds>",
    }
    assert (await harness.run_tool("stop_agent", {"task_id": queued_id}, harness.runtime())).ok()["stopped"]
    cancelled = (await harness.run_tool("get_agent_progress", {"task_id": queued_id}, harness.runtime())).ok()
    assert {key: cancelled[key] for key in ("task_id", "status", "tool_name", "note")} == {
        "task_id": queued_id,
        "status": "cancelled",
        "tool_name": "ResearchAgent",
        "note": "It was stopped; no result will arrive.",
    }

    assert cancelled["recorded_activity"] == []
    assert cancelled["completed_descendant_tool_executions"] == []

    await harness.root_turn("FAIL")
    (_, failing_id) = await harness.background_task_ids("ResearchAgent")
    await harness.wait_for_status(failing_id, {"failed"})
    failed = (await harness.run_tool("get_agent_progress", {"task_id": failing_id}, harness.runtime())).ok()
    assert {key: failed[key] for key in ("task_id", "status", "tool_name", "note", "error")} == {
        "task_id": failing_id,
        "status": "failed",
        "tool_name": "ResearchAgent",
        "note": "Its failure is reported in a follow-up turn.",
        "error": failed["error"],
    }
    assert isinstance(failed["error"], str) and failed["error"]
    harness.assert_clean()


async def test_progress_is_scoped_bounded_and_fails_closed(children) -> None:
    """Fails when another user, agent or conversation can read the task, when an unknown id gives no catalog,
    when a missing conversation fails open, or when the read grows with the child's transcript."""
    gate = asyncio.Event()

    async def script(call: ProviderCall) -> list[Any]:
        if call.agent == "MainAgent":
            return _script(call)
        if call.follows_own_reply or call.last_tool_results():
            return ["finished"]
        await asyncio.wait_for(gate.wait(), SETTLE_TIMEOUT_SECONDS)
        return ["finished"]

    harness: BackgroundChildren = await children(script)
    await harness.root_turn("START")
    (task_id,) = await harness.background_task_ids("ResearchAgent")
    child_call_id = await harness.call_id_of(task_id)
    await harness.wait_for_status(task_id, {"processing"})

    base = await ConversationService.reserve_conversation_part_seq_block(harness.conversation_id, block_size=2000)
    await harness.execute(
        """
        INSERT INTO conversation_parts
            (id, conversation_id, part_type, seq, content, call_id, parent_call_id, root_call_id, tool_name,
             input_data, status, started_at, completed_at, display_metadata, extra_metadata)
        SELECT 'bulk_' || g, :conversation_id,
               CASE WHEN g % 2 = 0 THEN 'agent_text' ELSE 'tool_request' END,
               :base + g,
               CASE WHEN g % 2 = 0 THEN 'note ' || g END,
               CASE WHEN g % 2 = 0 THEN :scope ELSE 'bulk_call_' || g END,
               :scope, :scope,
               CASE WHEN g % 2 = 0 THEN NULL ELSE 'recall_memory' END,
               CASE WHEN g % 2 = 0 THEN NULL ELSE '{}'::jsonb END,
               CASE WHEN g % 2 = 0 THEN 'completed' WHEN g % 3 = 0 THEN 'failed' ELSE 'completed' END,
               now() at time zone 'utc', now() at time zone 'utc', '{}'::jsonb, '{}'::jsonb
        FROM generate_series(0, 1999) AS g
        """,
        {"conversation_id": harness.conversation_id, "base": base, "scope": child_call_id},
    )

    async with harness.count_statements() as statements:
        digest = (await harness.run_tool("get_agent_progress", {"task_id": task_id}, harness.runtime())).ok()
    assert 1 <= len(statements) <= 3, statements
    assert digest["tool_calls_completed"] == 667
    assert digest["tool_calls_failed"] == 333
    assert len(digest["recent_activity"]) == 5
    assert digest["latest_message"] == "note 1998"
    assert digest["waiting_on"] == "model"

    job_before = await harness.job(task_id)
    other_conversation = await harness.new_conversation()
    for caller, runtime in {
        "other user": harness.runtime(user_id="afp:v1:other-user"),
        "other agent": harness.runtime(agent="ResearchAgent"),
        "other conversation": harness.runtime(conversation_id=other_conversation),
    }.items():
        error = (await harness.run_tool("get_agent_progress", {"task_id": task_id}, runtime)).failed("TASK_NOT_FOUND")
        assert error["error_info"]["details"]["available_tasks"] == [], caller
    assert (await harness.job(task_id))["status"] == job_before["status"] == "processing"

    unknown = (await harness.run_tool("get_agent_progress", {"task_id": "ResearchAgent"}, harness.runtime())).failed(
        "TASK_NOT_FOUND"
    )
    assert unknown["error_info"]["details"]["available_tasks"] == [{"task_id": task_id, "tool_name": "ResearchAgent"}]
    (await harness.run_tool("get_agent_progress", {"task_id": task_id}, harness.runtime(conversation_id=None))).failed(
        "MISSING_CONTEXT"
    )
    retired = await harness.run_tool(
        "get_agent_progress", {"task_id": task_id, "question": "How is it going?"}, harness.runtime()
    )
    assert retired.error is not None and retired.error["error_type"] == "ToolValidationError"
    assert "Unknown parameter 'question'" in retired.error["error_message"]

    gate.set()
    await harness.wait_for_status(task_id, {"completed"})
    harness.assert_clean()
