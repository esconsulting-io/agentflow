from __future__ import annotations

from typing import Any

import pytest

from framework.models.executable import Event, EventType
from framework.services import agent_chat_runtime


class CollectingSink:
    def __init__(self, *, fail_after: int | None = None) -> None:
        self.events: list[Any] = []
        self.finished = False
        self.fail_after = fail_after

    async def publish(self, event: Any) -> None:
        if self.fail_after is not None and len(self.events) >= self.fail_after:
            raise RuntimeError("sink unavailable")
        self.events.append(event)

    async def finish(self) -> None:
        self.finished = True


async def _events(*events: Any):
    for event in events:
        yield event


def test_error_info_from_event_preserves_explicit_empty_message() -> None:
    info = agent_chat_runtime.error_info_from_event(
        {"type": "error", "content": {"error_type": "ValueError", "error_message": ""}}
    )

    assert info["error_message"] == ""


@pytest.mark.asyncio
async def test_consume_agent_chat_stream_publishes_events_and_finalizes(monkeypatch) -> None:
    finalized: dict[str, Any] = {}
    released: dict[str, Any] = {}
    scheduled: dict[str, Any] = {}

    async def finish_run(**kwargs: Any) -> None:
        finalized.update(kwargs)

    async def release_lock(*args: Any, **kwargs: Any) -> None:
        released["args"] = args
        released["kwargs"] = kwargs

    def schedule_memory(*args: Any, **kwargs: Any) -> None:
        scheduled["args"] = args
        scheduled["kwargs"] = kwargs

    async def record_marker(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(agent_chat_runtime, "finish_conversation_run_best_effort", finish_run)
    monkeypatch.setattr(agent_chat_runtime, "release_request_lock", release_lock)
    monkeypatch.setattr(agent_chat_runtime, "schedule_memory_creation", schedule_memory)
    monkeypatch.setattr(agent_chat_runtime, "record_conversation_run_event_markers", record_marker)

    sink = CollectingSink()
    result = await agent_chat_runtime.consume_agent_chat_stream(
        event_generator=_events(
            Event(EventType.DELTA, call_id="root", content="hello"),
            Event(EventType.END, call_id="root", content={"result": "ok"}),
        ),
        sink=sink,
        conversation_id="conv_123",
        user_id="auth0|u",
        tenant_name="tenant-a",
        agent_id="agent_123",
        root_call_id="root",
        request_lock_acquired=True,
        request_lock_key=("conv_123", "msg_123"),
        request_lock_owner_token="owner-token",
        conversation_run_id="run_123",
        in_progress_marker_id="marker_123",
    )

    assert result.status == "completed"
    assert result.error_info is None
    assert result.sink_failed is False
    assert [event.type for event in sink.events] == [EventType.DELTA, EventType.END]
    assert sink.finished is True
    assert finalized["status"] == "completed"
    assert finalized["run_id"] == "run_123"
    assert released["args"] == ("tenant-a", "conv_123", "msg_123")
    assert released["kwargs"] == {"owner_token": "owner-token"}
    assert scheduled["args"] == ("conv_123", "auth0|u", "tenant-a")
    assert scheduled["kwargs"] == {"agent_id": "agent_123"}


@pytest.mark.asyncio
async def test_consume_agent_chat_stream_finalizes_when_sink_fails(monkeypatch) -> None:
    finalized: dict[str, Any] = {}

    async def finish_run(**kwargs: Any) -> None:
        finalized.update(kwargs)

    async def release_lock(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def record_marker(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(agent_chat_runtime, "finish_conversation_run_best_effort", finish_run)
    monkeypatch.setattr(agent_chat_runtime, "release_request_lock", release_lock)
    monkeypatch.setattr(agent_chat_runtime, "schedule_memory_creation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(agent_chat_runtime, "record_conversation_run_event_markers", record_marker)

    sink = CollectingSink(fail_after=1)
    result = await agent_chat_runtime.consume_agent_chat_stream(
        event_generator=_events(
            Event(EventType.DELTA, call_id="root", content="hello"),
            Event(EventType.DELTA, call_id="root", content="world"),
            Event(EventType.END, call_id="root", content={"result": "ok"}),
        ),
        sink=sink,
        conversation_id="conv_123",
        user_id="auth0|u",
        tenant_name="tenant-a",
        agent_id="agent_123",
        root_call_id="root",
        request_lock_acquired=False,
        request_lock_key=None,
        request_lock_owner_token=None,
        conversation_run_id="run_123",
        in_progress_marker_id="marker_123",
    )

    assert result.status == "completed"
    assert result.sink_failed is True
    assert len(sink.events) == 1
    assert sink.finished is True
    assert finalized["status"] == "completed"
    assert finalized["run_id"] == "run_123"
