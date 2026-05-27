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


def test_error_info_from_end_result_preserves_explicit_falsy_error_message() -> None:
    assert agent_chat_runtime.error_info_from_end_result({"error_type": "ToolError", "error_message": ""}) == {
        "error_type": "ToolError",
        "error_message": "",
    }
    assert agent_chat_runtime.error_info_from_end_result({"success": False, "error_message": 0}) == {
        "error_type": "ToolError",
        "error_message": "0",
    }


def test_derive_run_status_ignores_child_tool_errors() -> None:
    status, error_info = agent_chat_runtime.derive_run_status_from_events(
        [
            {"type": "error", "call_id": "tool_call_1", "root_call_id": "root_call"},
            {"type": "end", "call_id": "root_call", "root_call_id": "root_call"},
        ],
        root_call_id="root_call",
    )

    assert status == "completed"
    assert error_info is None


def test_derive_run_status_fails_on_root_error_only() -> None:
    status, error_info = agent_chat_runtime.derive_run_status_from_events(
        [{"type": "error", "call_id": "root_call", "root_call_id": "root_call", "content": {"message": "boom"}}],
        root_call_id="root_call",
    )

    assert status == "failed"
    assert error_info is not None


def test_derive_run_status_preserves_explicit_empty_root_error_message() -> None:
    status, error_info = agent_chat_runtime.derive_run_status_from_events(
        [
            {
                "type": "error",
                "call_id": "root_call",
                "root_call_id": "root_call",
                "content": {"error_type": "ValueError", "error_message": ""},
            }
        ],
        root_call_id="root_call",
    )

    assert status == "failed"
    assert error_info is not None
    assert error_info["error_message"] == ""


def test_derive_run_status_classifies_operation_cancelled() -> None:
    status, error_info = agent_chat_runtime.derive_run_status_from_events(
        [
            {
                "type": EventType.ERROR.value,
                "call_id": "root-call",
                "root_call_id": "root-call",
                "content": {
                    "error_type": "OperationCancelled",
                    "error_message": "Operation cancelled by user request",
                },
            }
        ],
        root_call_id="root-call",
    )

    assert status == "cancelled"
    assert error_info["error_type"] == "OperationCancelled"


def test_derive_run_status_treats_root_end_error_result_as_failed() -> None:
    status, error_info = agent_chat_runtime.derive_run_status_from_events(
        [
            {
                "type": "end",
                "call_id": "root_1",
                "root_call_id": "root_1",
                "content": {
                    "result": {
                        "error_message": "tool failed before producing output",
                        "error_type": "ToolError",
                    }
                },
            }
        ],
        root_call_id="root_1",
    )

    assert status == "failed"
    assert error_info["error_type"] == "ToolError"


def test_derive_run_status_does_not_treat_business_error_message_field_as_failure() -> None:
    status, error_info = agent_chat_runtime.derive_run_status_from_events(
        [
            {
                "type": "end",
                "call_id": "root_1",
                "root_call_id": "root_1",
                "content": {"result": {"error_message": "stored CRM field value"}},
            }
        ],
        root_call_id="root_1",
    )

    assert status == "completed"
    assert error_info is None


def test_derive_run_status_ignores_child_end_error_when_root_completes() -> None:
    status, error_info = agent_chat_runtime.derive_run_status_from_events(
        [
            {
                "type": "end",
                "call_id": "tool_1",
                "parent_call_id": "root_1",
                "root_call_id": "root_1",
                "content": {"result": {"error_message": "child failed"}},
            },
            {
                "type": "end",
                "call_id": "root_1",
                "root_call_id": "root_1",
                "content": {"result": "handled"},
            },
        ],
        root_call_id="root_1",
    )

    assert status == "completed"
    assert error_info is None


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
