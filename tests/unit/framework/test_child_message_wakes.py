import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.services.root_agent_follow_up_service import AgentFollowUpResult
from tests.fixtures.batch_jobs import make_batch_job_ownership


@pytest.mark.asyncio
async def test_wake_parent_surfaces_a_failed_follow_up_for_durable_retry(monkeypatch):
    async def _trigger_agent_follow_up(**kwargs):
        return AgentFollowUpResult(
            seed_part_id=kwargs["seed_part_id"],
            skipped=False,
            error={"error_message": "parent model failed"},
        )

    monkeypatch.setattr("framework.batch.processor.trigger_agent_follow_up", _trigger_agent_follow_up)
    monkeypatch.setattr("framework.batch.processor._conversation_root_agent_has_tool", AsyncMock(return_value=True))

    from framework.batch.processor import wake_parent_with_child_message

    with pytest.raises(RuntimeError, match="parent model failed"):
        await wake_parent_with_child_message(
            job_id="sub_agent_sub_call_1",
            conversation_id="conv_1",
            sub_agent_name="ResearchAgent",
            child_call_id="sub_call_1",
            message="Need a decision.",
            wants_reply=True,
            seq=51,
        )


# ---------------------------------------------------------------------------
# Wake-lifecycle hardening: interim capacity, aggregate budget, signals.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_interim_wake_semaphore_bounds_concurrent_parent_wakes(monkeypatch):
    """CAPACITY: the interim-wake semaphore caps how many parent-wake turns run at
    once. With the cap at 2, no more than 2 concurrent wake_parent_with_child_message
    parent turns run even when many fire together. Before the cap the interim wake
    ran as a bare fire-and-forget task with no ceiling (peak == N)."""
    from framework.batch import wake_throttle
    from framework.batch.processor import wake_parent_with_child_message

    wake_throttle._reset_for_testing()
    monkeypatch.setenv("INTERIM_WAKE_CONCURRENCY", "2")

    running = 0
    peak = 0
    release = asyncio.Event()

    async def _trigger_agent_follow_up(**_kwargs):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        try:
            await release.wait()
        finally:
            running -= 1
        return AgentFollowUpResult(seed_part_id="seed", skipped=False)

    monkeypatch.setattr("framework.batch.processor.trigger_agent_follow_up", _trigger_agent_follow_up)
    monkeypatch.setattr("framework.batch.processor._conversation_root_agent_has_tool", AsyncMock(return_value=True))

    wakes = [
        asyncio.create_task(
            wake_parent_with_child_message(
                job_id=f"sub_agent_call_{i}",
                conversation_id=f"conv_{i}",
                sub_agent_name="ResearchAgent",
                child_call_id=f"call_{i}",
                message="Heads up.",
                wants_reply=False,
                seq=i,
            )
        )
        for i in range(6)
    ]
    # Let the semaphore admit as many parent turns as the cap allows.
    await asyncio.sleep(0.05)
    assert peak == 2, f"expected at most 2 concurrent interim wakes, saw peak {peak}"
    assert running == 2

    release.set()
    await asyncio.wait_for(asyncio.gather(*wakes), timeout=2.0)
    assert peak == 2


@pytest.mark.asyncio
async def test_completion_follow_up_not_gated_by_interim_wake_cap(monkeypatch):
    """REGRESSION (F1 guard): a sub-agent COMPLETION follow-up runs inline,
    bounded only by the worker pool — it must NOT be gated by the interim-wake
    semaphore. With the interim cap fully saturated (all slots held), a completion
    follow-up still runs to completion promptly. A prior design routed completions
    through the same global wake semaphore, starving cross-tenant completions."""
    from framework.batch import wake_throttle
    from framework.batch.processor import _finalize_background_job

    wake_throttle._reset_for_testing()
    monkeypatch.setenv("INTERIM_WAKE_CONCURRENCY", "1")

    # Saturate the single interim slot and hold it for the whole test, modeling a
    # long-running interim parent-wake turn occupying the cap.
    held = asyncio.Event()

    async def _hold_interim_slot():
        async with wake_throttle.interim_wake_slot():
            await held.wait()

    hold_task = asyncio.create_task(_hold_interim_slot())
    await asyncio.sleep(0.01)  # let it acquire the only slot
    assert wake_throttle.interim_wake_slot().locked()

    completion_ran = asyncio.Event()
    events: list[tuple[str, Any]] = []

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        async def commit(self):
            events.append(("commit", None))

        async def rollback(self):
            events.append(("rollback", None))

    session = _Session()

    async def _mark_terminal(_session, **kwargs):
        assert _session is session
        events.append(("mark_terminal", kwargs))
        return True

    async def _enqueue_outbox(_session, handler, payload):
        assert _session is session
        events.append(("enqueue_outbox", {"handler": handler, "payload": payload}))
        return "outbox_1"

    def _schedule_outbox(outbox_id, handler, payload):
        events.append(("schedule_outbox", {"outbox_id": outbox_id, "handler": handler, "payload": payload}))
        completion_ran.set()

    async def _complete_execution_part(**kwargs):
        events.append(("complete_execution_part", kwargs))
        return SimpleNamespace(id="sub_call_done__response")

    async def _clear_last_response_id(conversation_id):
        events.append(("clear_last_response_id", conversation_id))
        return None

    async def _notify(conversation_id):
        events.append(("notify", conversation_id))

    async def _get_database():
        class _DB:
            def async_session_factory(self):
                return session

            async def get_parts_by_call_id(self, _call_id):
                return []

        return _DB()

    monkeypatch.setattr(
        "framework.batch.processor.mark_async_job_terminal_in_session",
        _mark_terminal,
    )
    monkeypatch.setattr(
        "framework.services.execution_service.ExecutionService.complete_execution_part",
        _complete_execution_part,
    )
    monkeypatch.setattr("framework.batch.processor.enqueue_outbox_in_session", _enqueue_outbox)
    monkeypatch.setattr("framework.batch.processor.schedule_outbox_apply", _schedule_outbox)
    monkeypatch.setattr("framework.batch.processor.notify_conversation_stream_changed", _notify)
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.clear_last_response_id",
        _clear_last_response_id,
    )
    monkeypatch.setattr("framework.batch.processor.get_database", _get_database)

    try:
        await asyncio.wait_for(
            _finalize_background_job(
                ownership=make_batch_job_ownership("sub_agent_done"),
                role="sub-agent",
                tool_call_id="sub_call_done",
                tool_name="ResearchAgent",
                conversation_id="conv_done",
                success=True,
                background_result={"ok": True},
            ),
            timeout=2.0,
        )
        # The completion follow-up ran even though the interim slot stays held.
        assert completion_ran.is_set()
        assert wake_throttle.interim_wake_slot().locked()
        assert [event[0] for event in events] == [
            "mark_terminal",
            "complete_execution_part",
            "enqueue_outbox",
            "commit",
            "notify",
            "clear_last_response_id",
            "schedule_outbox",
        ]
        assert events[2][1]["payload"] == {
            "job_id": "sub_agent_done",
            "conversation_id": "conv_done",
            "role": "sub-agent",
            "tool_name": "ResearchAgent",
            "tool_call_id": "sub_call_done",
            "success": True,
            "result": {"ok": True},
            "trigger_type": "background_sub_agent",
            "trigger_display": "Background sub-agent completed",
        }
    finally:
        held.set()
        await asyncio.wait_for(hold_task, timeout=2.0)


@pytest.mark.asyncio
async def test_completion_follow_up_outbox_enqueue_failure_rolls_back_terminal_state(monkeypatch):
    from framework.batch.processor import _finalize_background_job

    events: list[tuple[str, Any]] = []

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        async def commit(self):
            events.append(("commit", None))

        async def rollback(self):
            events.append(("rollback", None))

    session = _Session()

    async def _mark_terminal(_session, **kwargs):
        assert _session is session
        events.append(("mark_terminal", kwargs))
        return True

    async def _complete_execution_part(**kwargs):
        events.append(("complete_execution_part", kwargs))
        return SimpleNamespace(id="sub_call_done__response")

    async def _enqueue_outbox(*_args, **_kwargs):
        events.append(("enqueue_outbox", None))
        raise RuntimeError("outbox insert failed")

    async def _get_database():
        class _DB:
            def async_session_factory(self):
                return session

            async def get_parts_by_call_id(self, _call_id):
                return []

        return _DB()

    logged_errors: list[tuple[str, dict[str, Any]]] = []

    def _log_error(message, **kwargs):
        logged_errors.append((message, kwargs))

    monkeypatch.setattr(
        "framework.batch.processor.mark_async_job_terminal_in_session",
        _mark_terminal,
    )
    monkeypatch.setattr(
        "framework.services.execution_service.ExecutionService.complete_execution_part",
        _complete_execution_part,
    )
    monkeypatch.setattr("framework.batch.processor.enqueue_outbox_in_session", _enqueue_outbox)
    monkeypatch.setattr(
        "framework.batch.processor.schedule_outbox_apply", lambda *_args: events.append(("schedule", None))
    )
    monkeypatch.setattr(
        "framework.batch.processor.notify_conversation_stream_changed",
        lambda *_args, **_kwargs: events.append(("notify", None)),
    )
    monkeypatch.setattr("framework.batch.processor.get_database", _get_database)
    monkeypatch.setattr("framework.batch.processor.logger.error", _log_error)

    await _finalize_background_job(
        ownership=make_batch_job_ownership("sub_agent_done"),
        role="sub-agent",
        tool_call_id="sub_call_done",
        tool_name="ResearchAgent",
        conversation_id="conv_done",
        success=True,
        background_result={"ok": True},
    )

    assert [event[0] for event in events] == [
        "mark_terminal",
        "complete_execution_part",
        "enqueue_outbox",
        "rollback",
    ]
    assert logged_errors[0][0] == "Failed to finalize background sub-agent job"
    assert logged_errors[0][1]["extra"]["error"] == "outbox insert failed"


@pytest.mark.asyncio
async def test_finalize_ignores_non_contract_terminal_outcome_in_result_body(monkeypatch):
    """A tool result that happens to carry a non-contract ``terminal_outcome``
    key must not strand finalization — the stray value is dropped, not raised.
    """
    from framework.batch.processor import _finalize_background_job

    events: list[tuple[str, Any]] = []

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        async def commit(self):
            events.append(("commit", None))

        async def rollback(self):
            events.append(("rollback", None))

    session = _Session()

    async def _mark_terminal(_session, **kwargs):
        events.append(("mark_terminal", kwargs))
        return True

    async def _complete_execution_part(**kwargs):
        events.append(("complete_execution_part", kwargs))
        return SimpleNamespace(id="sub_call_stray__response")

    async def _enqueue_outbox(*_args, **_kwargs):
        events.append(("enqueue_outbox", None))
        return "outbox_row_1"

    async def _get_database():
        class _DB:
            def async_session_factory(self):
                return session

            async def get_parts_by_call_id(self, _call_id):
                return []

        return _DB()

    monkeypatch.setattr(
        "framework.batch.processor.mark_async_job_terminal_in_session",
        _mark_terminal,
    )
    monkeypatch.setattr(
        "framework.services.execution_service.ExecutionService.complete_execution_part",
        _complete_execution_part,
    )
    monkeypatch.setattr("framework.batch.processor.enqueue_outbox_in_session", _enqueue_outbox)
    monkeypatch.setattr(
        "framework.batch.processor.schedule_outbox_apply", lambda *_args: events.append(("schedule", None))
    )
    monkeypatch.setattr(
        "framework.batch.processor.notify_conversation_stream_changed",
        lambda *_args, **_kwargs: events.append(("notify", None)),
    )
    monkeypatch.setattr("framework.batch.processor.get_database", _get_database)

    await _finalize_background_job(
        ownership=make_batch_job_ownership("sub_agent_stray"),
        role="sub-agent",
        tool_call_id="sub_call_stray",
        tool_name="ResearchAgent",
        conversation_id="conv_stray",
        success=True,
        background_result={"ok": True, "terminal_outcome": "not_a_contract_value"},
    )

    event_names = [event[0] for event in events]
    assert "commit" in event_names
    assert "rollback" not in event_names
    complete_kwargs = next(kwargs for name, kwargs in events if name == "complete_execution_part")
    assert complete_kwargs["status"] == "completed"
    assert complete_kwargs["extra_metadata"] is None


@pytest.mark.asyncio
async def test_wake_parent_prompt_directs_reply_when_wants_reply(monkeypatch):
    """A reply request names the delivery tool without assuming stale child status."""
    seed_calls: dict = {}

    async def _trigger_agent_follow_up(**kwargs):
        seed_calls.update(kwargs)
        return AgentFollowUpResult(seed_part_id=kwargs["seed_part_id"], skipped=False)

    monkeypatch.setattr("framework.batch.processor.trigger_agent_follow_up", _trigger_agent_follow_up)
    monkeypatch.setattr("framework.batch.processor._conversation_root_agent_has_tool", AsyncMock(return_value=True))

    from framework.batch.processor import wake_parent_with_child_message

    await wake_parent_with_child_message(
        job_id="sub_agent_sub_call_1",
        conversation_id="conv_1",
        sub_agent_name="ResearchAgent",
        child_call_id="sub_call_1",
        message="Which dataset should I use?",
        wants_reply=True,
        seq=7,
    )
    prompt = seed_calls["prompt"]
    assert "message_sub_agent" in prompt
    assert "if the task still accepts messages" in prompt
    assert "claiming it remains blocked" in prompt
    assert "sub_agent_sub_call_1" in prompt
