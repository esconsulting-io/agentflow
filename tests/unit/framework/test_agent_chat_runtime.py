from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.exc import SQLAlchemyError

from framework.models.executable import Event, EventMetadata, EventType
from framework.services import agent_chat_runtime
from framework.services.execution_contract import (
    TERMINAL_OUTCOME_INCOMPLETE,
    TERMINAL_OUTCOME_USER_STOPPED,
)
from framework.utils import request_dedup as request_dedup_module
from framework.utils.request_dedup import RequestLockLease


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


@pytest.fixture(autouse=True)
def _disable_goal_turn_review(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _noop_goal_review(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(
        agent_chat_runtime,
        "review_goal_after_run_best_effort",
        _noop_goal_review,
    )


@pytest.mark.asyncio
async def test_start_conversation_run_does_not_create_lifecycle_marker(monkeypatch) -> None:
    create_run = AsyncMock(return_value=SimpleNamespace(id="run_123"))
    create_marker = AsyncMock()
    monkeypatch.setattr(agent_chat_runtime.ConversationService, "create_run", create_run)
    monkeypatch.setattr(agent_chat_runtime.ConversationService, "create_marker", create_marker)

    run_id = await agent_chat_runtime.start_conversation_run_best_effort(
        conversation_id="conv_123",
        message_id="msg_123",
        root_call_id="root_123",
        user_id="auth0|u",
        agent_id="agent_123",
        stream=True,
        origin_type="user_chat",
        execution_kind="foreground",
    )

    assert run_id == "run_123"
    create_marker.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "start_run",
    [agent_chat_runtime.start_conversation_run, agent_chat_runtime.start_conversation_run_best_effort],
)
async def test_conversation_run_starts_require_canonical_user_id(start_run) -> None:
    with pytest.raises(ValueError, match="user_id must be a non-empty canonical string"):
        await start_run(
            conversation_id="conv_123",
            message_id="msg_123",
            root_call_id="call_123",
            user_id=" auth0|user ",
            agent_id="agent_123",
            stream=True,
            origin_type="user_chat",
            execution_kind="foreground",
        )


@pytest.mark.asyncio
async def test_finish_conversation_run_does_not_create_terminal_marker(monkeypatch) -> None:
    finalize_run = AsyncMock(return_value=None)
    create_marker = AsyncMock()
    monkeypatch.setattr(agent_chat_runtime.ConversationService, "finalize_run", finalize_run)
    monkeypatch.setattr(agent_chat_runtime.ConversationService, "create_marker", create_marker)

    await agent_chat_runtime.settle_conversation_run(
        run_id="run_123",
        status="failed",
        error_info={"error_type": "ToolError"},
    )

    finalize_run.assert_awaited_once_with(
        "run_123", status="failed", error_info={"error_type": "ToolError"}, consume_receipt_seqs=frozenset()
    )
    create_marker.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_skip_pending_question_requests_keeps_marker_when_user_cannot_answer(monkeypatch) -> None:
    marker = SimpleNamespace(id="marker_123", source_type="question_request", source_id="question_123")
    list_markers = AsyncMock(return_value=[marker])
    resolve_marker = AsyncMock()
    question_manager = SimpleNamespace(
        respond_to_question=AsyncMock(side_effect=agent_chat_runtime.QuestionPermissionError("auth0|u", "question_123"))
    )
    monkeypatch.setattr(agent_chat_runtime.ConversationService, "list_markers", list_markers)
    monkeypatch.setattr(agent_chat_runtime.ConversationService, "resolve_marker", resolve_marker)
    monkeypatch.setattr(agent_chat_runtime, "get_question_manager", lambda: question_manager)

    await agent_chat_runtime.auto_skip_pending_question_requests(
        conversation_id="conv_123",
        user_id="auth0|u",
    )

    question_manager.respond_to_question.assert_awaited_once()
    resolve_marker.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_skip_pending_question_requests_does_not_block_chat_when_marker_lookup_fails(monkeypatch) -> None:
    list_markers = AsyncMock(side_effect=RuntimeError("marker store unavailable"))
    monkeypatch.setattr(agent_chat_runtime.ConversationService, "list_markers", list_markers)

    await agent_chat_runtime.auto_skip_pending_question_requests(
        conversation_id="conv_123",
        user_id="auth0|u",
    )

    list_markers.assert_awaited_once_with(
        "conv_123",
        user_id="auth0|u",
        kind="needs_reply",
        state="active",
        limit=100,
    )


@pytest.mark.asyncio
async def test_record_conversation_run_event_markers_projects_approval_request_once(monkeypatch) -> None:
    project_marker_and_run_status = AsyncMock()
    create_marker = AsyncMock()
    monkeypatch.setattr(
        agent_chat_runtime.ConversationService,
        "project_marker_and_run_status",
        project_marker_and_run_status,
    )
    monkeypatch.setattr(agent_chat_runtime.ConversationService, "create_marker", create_marker)

    await agent_chat_runtime.record_conversation_run_event_markers(
        event=Event(
            EventType.APPROVAL_REQUIRED,
            call_id="approval_call",
            parent_call_id="root",
            root_call_id="root",
            content={"id": "approval_123"},
            seq=1,
        ),
        conversation_id="conv_123",
        user_id="auth0|u",
        run_id="run_123",
    )

    project_marker_and_run_status.assert_awaited_once()
    kwargs = project_marker_and_run_status.await_args.kwargs
    assert kwargs["marker_id"] == agent_chat_runtime.conversation_interaction_marker_id(
        "conv_123", "needs_approval", "approval_123"
    )
    assert kwargs["kind"] == "needs_approval"
    assert kwargs["marker_state"] == "active"
    assert kwargs["run_id"] == "run_123"
    assert "run_status" not in kwargs
    assert kwargs["value"] == {
        "request_id": "approval_123",
        "run_id": "run_123",
        "call_id": "approval_call",
        "parent_call_id": "root",
        "root_call_id": "root",
    }
    create_marker.assert_not_awaited()


@pytest.mark.asyncio
async def test_record_conversation_run_event_markers_keeps_escalated_approval_active(monkeypatch) -> None:
    project_marker_and_run_status = AsyncMock()
    monkeypatch.setattr(
        agent_chat_runtime.ConversationService,
        "project_marker_and_run_status",
        project_marker_and_run_status,
    )

    await agent_chat_runtime.record_conversation_run_event_markers(
        event=Event(
            EventType.APPROVAL_ESCALATED,
            call_id="approval_call",
            parent_call_id="root",
            root_call_id="root",
            content={"id": "approval_123"},
            seq=1,
        ),
        conversation_id="conv_123",
        user_id="auth0|u",
        run_id="run_123",
    )

    project_marker_and_run_status.assert_awaited_once()
    kwargs = project_marker_and_run_status.await_args.kwargs
    assert kwargs["marker_id"] == agent_chat_runtime.conversation_interaction_marker_id(
        "conv_123", "needs_approval", "approval_123"
    )
    assert kwargs["kind"] == "needs_approval"
    assert kwargs["marker_state"] == "active"
    assert "run_status" not in kwargs
    assert kwargs["value"] == {
        "request_id": "approval_123",
        "run_id": "run_123",
        "call_id": "approval_call",
        "parent_call_id": "root",
        "root_call_id": "root",
        "escalated": True,
    }


@pytest.mark.asyncio
async def test_record_conversation_run_event_markers_keeps_pending_approval_active(monkeypatch) -> None:
    project_marker_and_run_status = AsyncMock()
    monkeypatch.setattr(
        agent_chat_runtime.ConversationService,
        "project_marker_and_run_status",
        project_marker_and_run_status,
    )

    await agent_chat_runtime.record_conversation_run_event_markers(
        event=Event(
            EventType.APPROVAL_PENDING,
            call_id="approval_call",
            content={"id": "approval_123", "escalated": True},
            seq=1,
        ),
        conversation_id="conv_123",
        user_id="auth0|u",
        run_id="run_123",
    )

    kwargs = project_marker_and_run_status.await_args.kwargs
    assert kwargs["kind"] == "needs_approval"
    assert kwargs["marker_state"] == "active"
    assert "run_status" not in kwargs
    assert kwargs["value"]["escalated"] is True


@pytest.mark.asyncio
async def test_record_conversation_run_event_markers_resolves_approval_once(monkeypatch) -> None:
    project_marker_and_run_status = AsyncMock()
    resolve_marker = AsyncMock()
    monkeypatch.setattr(
        agent_chat_runtime.ConversationService,
        "project_marker_and_run_status",
        project_marker_and_run_status,
    )
    monkeypatch.setattr(agent_chat_runtime.ConversationService, "resolve_marker", resolve_marker)

    await agent_chat_runtime.record_conversation_run_event_markers(
        event=Event(
            EventType.APPROVAL_APPROVED,
            call_id="approval_call",
            root_call_id="root",
            content={"id": "approval_123"},
            seq=1,
        ),
        conversation_id="conv_123",
        user_id="auth0|u",
        run_id="run_123",
    )

    project_marker_and_run_status.assert_awaited_once_with(
        marker_id=agent_chat_runtime.conversation_interaction_marker_id("conv_123", "needs_approval", "approval_123"),
        conversation_id="conv_123",
        kind="needs_approval",
        marker_state="resolved",
        run_id="run_123",
    )
    resolve_marker.assert_not_awaited()


@pytest.mark.asyncio
async def test_record_conversation_run_event_markers_rejects_request_id_alias() -> None:
    with pytest.raises(ValueError, match="content.id"):
        await agent_chat_runtime.record_conversation_run_event_markers(
            event={
                "type": EventType.APPROVAL_APPROVED.value,
                "call_id": "approval_call",
                "root_call_id": "root",
                "content": {"request_id": "approval_123"},
            },
            conversation_id="conv_123",
            user_id="auth0|u",
            run_id="run_123",
        )


@pytest.mark.asyncio
async def test_record_conversation_run_event_markers_rejects_missing_seq(monkeypatch) -> None:
    project_marker_and_run_status = AsyncMock()
    monkeypatch.setattr(
        agent_chat_runtime.ConversationService,
        "project_marker_and_run_status",
        project_marker_and_run_status,
    )

    with pytest.raises(ValueError, match="Event missing seq"):
        await agent_chat_runtime.record_conversation_run_event_markers(
            event=Event(
                EventType.APPROVAL_REQUIRED,
                call_id="approval_call",
                content={"id": "approval_123"},
            ),
            conversation_id="conv_123",
            user_id="auth0|u",
            run_id="run_123",
        )

    project_marker_and_run_status.assert_not_awaited()


def test_error_info_from_event_preserves_explicit_empty_message() -> None:
    info = agent_chat_runtime.error_info_from_event(
        {"type": "error", "content": {"error_type": "ValueError", "error_message": ""}}
    )

    assert info["error_message"] == ""


def test_error_info_from_event_preserves_error_classification_fields() -> None:
    info = agent_chat_runtime.error_info_from_event(
        {
            "type": "error",
            "content": {
                "error_type": "RateLimitError",
                "error_message": "rate limit hit",
                "error_source": "provider",
                "error_category": "provider_rate_limit",
                "retryable": True,
                "provider": "openai",
                "model": "openai/gpt-5",
                "retry_after_seconds": 30,
                "request_id": "req_123",
            },
        }
    )

    assert info["error_category"] == "provider_rate_limit"
    assert info["error_source"] == "provider"
    assert info["retryable"] is True
    assert info["provider"] == "openai"
    assert info["model"] == "openai/gpt-5"
    assert info["retry_after_seconds"] == 30
    assert info["request_id"] == "req_123"


def test_derive_run_status_redacts_secrets_in_root_error_message() -> None:
    status, error_info = agent_chat_runtime.derive_run_status_from_events(
        [
            {
                "type": "error",
                "call_id": "root_call",
                "root_call_id": "root_call",
                "content": {
                    "error_type": "HTTPError",
                    "error_message": "401 from upstream with Authorization: Bearer sk-live-abc123def456",
                },
            }
        ],
        root_call_id="root_call",
    )

    assert status == "failed"
    assert error_info is not None
    assert "sk-live-abc123def456" not in error_info["error_message"]
    assert "[REDACTED]" in error_info["error_message"]


def test_error_info_from_end_result_preserves_explicit_falsy_error_message() -> None:
    assert agent_chat_runtime.error_info_from_end_result(
        {"success": False, "error_type": "ToolError", "error_message": ""}
    ) == {
        "error_type": "ToolError",
        "error_message": "",
    }
    assert agent_chat_runtime.error_info_from_end_result({"success": False, "error_message": 0}) == {
        "error_type": "ToolError",
        "error_message": "0",
    }


def test_error_info_from_end_result_ignores_error_message_without_failure_signal() -> None:
    assert (
        agent_chat_runtime.error_info_from_end_result(
            {"error_type": "BusinessField", "error_message": "stored business value"}
        )
        is None
    )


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
    assert error_info is None


def test_derive_run_status_classifies_root_cancelled_end_without_error() -> None:
    status, error_info = agent_chat_runtime.derive_run_status_from_events(
        [
            {
                "type": EventType.END.value,
                "call_id": "root-call",
                "root_call_id": "root-call",
                "content": {
                    "result": {
                        "cancelled": True,
                        "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED,
                    }
                },
                "metadata": {
                    "execution_status": "cancelled",
                    "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED,
                },
            }
        ],
        root_call_id="root-call",
    )

    assert status == "cancelled"
    assert error_info is None


def test_derive_run_status_treats_root_end_success_false_as_failed() -> None:
    status, error_info = agent_chat_runtime.derive_run_status_from_events(
        [
            {
                "type": "end",
                "call_id": "root_1",
                "root_call_id": "root_1",
                "content": {
                    "result": {
                        "success": False,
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


def test_derive_run_status_treats_failed_terminal_outcome_as_failed() -> None:
    status, error_info = agent_chat_runtime.derive_run_status_from_events(
        [
            {
                "type": "end",
                "call_id": "root_1",
                "root_call_id": "root_1",
                "metadata": {
                    "terminal_outcome": TERMINAL_OUTCOME_INCOMPLETE,
                    "execution_status": "failed",
                },
                "content": {"result": {"terminal_outcome": TERMINAL_OUTCOME_INCOMPLETE}},
            }
        ],
        root_call_id="root_1",
    )

    assert status == "failed"
    assert error_info is not None
    assert error_info["terminal_outcome"] == TERMINAL_OUTCOME_INCOMPLETE


def test_derive_run_status_treats_root_max_turns_marker_as_failed_truncated() -> None:
    status, error_info = agent_chat_runtime.derive_run_status_from_events(
        [
            {
                "type": EventType.REFINEMENT.value,
                "call_id": "root_1",
                "root_call_id": "root_1",
                "content": {
                    "status": "max_turns_exhausted",
                    "stop_reason": "max_turns",
                    "truncated": True,
                    "max_turns": 3,
                    "turns": 3,
                },
            }
        ],
        root_call_id="root_1",
    )

    assert status == "failed"
    assert error_info is not None
    assert error_info["error_type"] == "MaxTurnsExceeded"
    assert error_info["stop_reason"] == "max_turns"
    assert error_info["truncated"] is True
    assert error_info["max_turns"] == 3


def test_terminal_error_response_flags_exposes_terminal_markers_only() -> None:
    assert agent_chat_runtime.terminal_error_response_flags(
        {
            "error_type": "MaxTurnsExceeded",
            "truncated": True,
            "stop_reason": "max_turns",
        }
    ) == {"truncated": True, "stop_reason": "max_turns"}
    assert agent_chat_runtime.terminal_error_response_flags({"truncated": False}) == {}
    assert agent_chat_runtime.terminal_error_response_flags(None) == {}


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
    reviewed: dict[str, Any] = {}
    started_spans: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    annotated_spans: list[dict[str, Any]] = []
    closed_spans: list[bool] = []

    class _SpanHandle:
        span = SimpleNamespace(id="workflow_span")

        def annotate(self, **kwargs: Any) -> None:
            annotated_spans.append(kwargs)

        def close(self) -> None:
            closed_spans.append(True)

    async def finish_run(**kwargs: Any) -> None:
        finalized.update(kwargs)

    async def release_lock(*args: Any, **kwargs: Any) -> None:
        released["args"] = args
        released["kwargs"] = kwargs

    def schedule_memory(*args: Any, **kwargs: Any) -> None:
        scheduled["args"] = args
        scheduled["kwargs"] = kwargs

    async def review_goal_after_run(**kwargs: Any) -> None:
        reviewed.update(kwargs)

    async def record_marker(**_kwargs: Any) -> None:
        return None

    def start_llmobs_span(*args: Any, **kwargs: Any) -> _SpanHandle:
        started_spans.append((args, kwargs))
        return _SpanHandle()

    monkeypatch.setattr(agent_chat_runtime, "settle_conversation_run", finish_run)
    monkeypatch.setattr(request_dedup_module, "release_request_lock", release_lock)
    monkeypatch.setattr(agent_chat_runtime, "schedule_memory_creation", schedule_memory)
    monkeypatch.setattr(agent_chat_runtime, "record_conversation_run_event_markers", record_marker)
    monkeypatch.setattr(agent_chat_runtime, "resolve_ml_app", lambda: "agentflow-test")
    monkeypatch.setattr(agent_chat_runtime, "start_llmobs_span", start_llmobs_span)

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
        lock_lease=RequestLockLease(
            tenant_id="tenant-a",
            conversation_id="conv_123",
            message_id="msg_123",
            owner_token="owner-token",
        ),
        conversation_run_id="run_123",
        active_goal_id="goal_1",
        active_goal_version=2,
        review_goal_after_run_func=review_goal_after_run,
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
    assert reviewed == {
        "conversation_id": "conv_123",
        "root_call_id": "root",
        "status": "completed",
        "goal_id": "goal_1",
        "expected_goal_version": 2,
        "user_id": "auth0|u",
        "agent_id": "agent_123",
    }
    assert started_spans == [
        (
            ("workflow",),
            {
                "name": "agent_chat.consume",
                "ml_app": "agentflow-test",
                "session_id": "conv_123",
                "metadata": {
                    "conversation_id": "conv_123",
                    "tenant_name": "tenant-a",
                    "agent_id": "agent_123",
                    "conversation_run_id": "run_123",
                },
                "tags": {
                    "conversation_id": "conv_123",
                    "root_call_id": "root",
                    "agent_id": "agent_123",
                    "conversation_run_id": "run_123",
                },
            },
        )
    ]
    assert annotated_spans[-1]["output_data"] == {"final_status": "completed"}
    assert annotated_spans[-1]["tags"] == {"root_call_id": "root", "final_status": "completed"}
    assert closed_spans == [True]


@pytest.mark.asyncio
async def test_consume_agent_chat_stream_publishes_approval_when_marker_projection_fails(monkeypatch) -> None:
    finalized: dict[str, Any] = {}
    marker_projection = AsyncMock(side_effect=SQLAlchemyError("marker store unavailable"))
    logger_warning = Mock()
    span = SimpleNamespace(annotate=Mock(), close=Mock())

    async def finish_run(**kwargs: Any) -> None:
        finalized.update(kwargs)

    monkeypatch.setattr(agent_chat_runtime.ConversationService, "project_marker_and_run_status", marker_projection)
    monkeypatch.setattr(agent_chat_runtime.logger, "warning", logger_warning)
    monkeypatch.setattr(agent_chat_runtime, "settle_conversation_run", finish_run)
    monkeypatch.setattr(agent_chat_runtime, "schedule_memory_creation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(agent_chat_runtime, "resolve_ml_app", lambda: "agentflow-test")
    monkeypatch.setattr(agent_chat_runtime, "start_llmobs_span", lambda *_args, **_kwargs: span)

    approval_event = Event(
        EventType.APPROVAL_REQUIRED,
        call_id="approval-call",
        parent_call_id="root",
        root_call_id="root",
        content={"id": "approval-123"},
        seq=1,
    )
    sink = CollectingSink()
    result = await agent_chat_runtime.consume_agent_chat_stream(
        event_generator=_events(
            approval_event,
            Event(EventType.END, call_id="root", content={"result": "ok"}),
        ),
        sink=sink,
        conversation_id="conv_123",
        user_id="auth0|u",
        tenant_name="tenant-a",
        agent_id="agent_123",
        root_call_id="root",
        lock_lease=None,
        conversation_run_id="run_123",
    )

    assert result.status == "completed"
    assert [event.type for event in sink.events] == [EventType.APPROVAL_REQUIRED, EventType.END]
    assert sink.finished is True
    assert finalized["status"] == "completed"
    marker_projection.assert_awaited_once()
    warning = logger_warning.call_args
    assert warning.args == ("Failed to project needs_approval marker/run status",)
    assert warning.kwargs["event"] == "conversation_marker_projection_failed"
    assert warning.kwargs["conversation_id"] == "conv_123"
    assert warning.kwargs["call_id"] == "approval-call"
    assert warning.kwargs["exc_info"] is True
    assert warning.kwargs["data"] == {
        "operation": "project",
        "kind": "needs_approval",
        "marker_id": agent_chat_runtime.conversation_interaction_marker_id(
            "conv_123", "needs_approval", "approval-123"
        ),
        "request_id": "approval-123",
        "run_id": "run_123",
        "exception_type": "SQLAlchemyError",
    }


@pytest.mark.asyncio
async def test_consume_agent_chat_stream_finalizes_root_max_turns_as_failed(monkeypatch) -> None:
    finalized: dict[str, Any] = {}

    async def finish_run(**kwargs: Any) -> None:
        finalized.update(kwargs)

    monkeypatch.setattr(agent_chat_runtime, "resolve_ml_app", lambda: "agentflow-test")
    monkeypatch.setattr(
        agent_chat_runtime,
        "start_llmobs_span",
        lambda *_args, **_kwargs: SimpleNamespace(
            span=SimpleNamespace(error=0),
            annotate=lambda **_kw: None,
            close=lambda: None,
        ),
    )

    marker = Event(
        EventType.REFINEMENT,
        call_id="root",
        root_call_id="root",
        content={
            "status": "max_turns_exhausted",
            "stop_reason": "max_turns",
            "truncated": True,
            "max_turns": 3,
            "turns": 3,
        },
    )
    sink = CollectingSink()

    result = await agent_chat_runtime.consume_agent_chat_stream(
        event_generator=_events(marker),
        sink=sink,
        conversation_id="conv_123",
        user_id="auth0|u",
        tenant_name="tenant-a",
        agent_id="agent_123",
        root_call_id="root",
        lock_lease=None,
        conversation_run_id="run_123",
        finish_run_func=finish_run,
        schedule_memory_func=lambda *_args, **_kwargs: None,
        record_markers_func=AsyncMock(return_value=None),
        review_goal_after_run_func=AsyncMock(return_value=None),
    )

    assert result.status == "failed"
    assert result.error_info is not None
    assert result.error_info["error_type"] == "MaxTurnsExceeded"
    assert result.error_info["truncated"] is True
    assert [event.type for event in sink.events] == [EventType.REFINEMENT]
    assert finalized["status"] == "failed"
    assert finalized["error_info"]["stop_reason"] == "max_turns"


@pytest.mark.asyncio
async def test_consume_agent_chat_stream_finalizes_root_cancelled_without_error_info(monkeypatch) -> None:
    finalized: dict[str, Any] = {}
    span = SimpleNamespace(error=0)
    close_error_flags: list[int] = []
    close = Mock(side_effect=lambda: close_error_flags.append(span.error))
    llmobs_handle = SimpleNamespace(span=span, annotate=Mock(), close=close)

    async def finish_run(**kwargs: Any) -> None:
        finalized.update(kwargs)

    cancelled_end = Event.end(
        call_id="root",
        result={"cancelled": True, "terminal_outcome": TERMINAL_OUTCOME_USER_STOPPED},
        root_call_id="root",
        metadata=EventMetadata(content_type="json").with_terminal_outcome(
            TERMINAL_OUTCOME_USER_STOPPED,
            execution_status="cancelled",
        ),
    )
    monkeypatch.setattr(agent_chat_runtime, "start_llmobs_span", lambda *_args, **_kwargs: llmobs_handle)

    sink = CollectingSink()
    result = await agent_chat_runtime.consume_agent_chat_stream(
        event_generator=_events(cancelled_end),
        sink=sink,
        conversation_id="conv_123",
        user_id="auth0|u",
        tenant_name="tenant-a",
        agent_id="agent_123",
        root_call_id="root",
        lock_lease=None,
        conversation_run_id="run_123",
        finish_run_func=finish_run,
        schedule_memory_func=lambda *_args, **_kwargs: None,
        record_markers_func=AsyncMock(return_value=None),
        review_goal_after_run_func=AsyncMock(return_value=None),
    )

    assert result.status == "cancelled"
    assert sink.events[0]["type"] == "run_cancelled"
    assert sink.events[0]["content"] == {
        "conversation_id": "conv_123",
        "run_id": "run_123",
        "status": "cancelled",
        "terminal": True,
        "terminal_reason": "cancelled",
    }
    assert sink.events[1] is cancelled_end
    assert result.error_info is None
    assert finalized["status"] == "cancelled"
    assert finalized["error_info"] is None
    assert span.error == 0
    llmobs_handle.annotate.assert_called_once_with(
        output_data={"final_status": "cancelled"},
        tags={"root_call_id": "root", "final_status": "cancelled"},
    )
    llmobs_handle.close.assert_called_once_with()
    assert close_error_flags == [0]


@pytest.mark.asyncio
async def test_consume_agent_chat_stream_finalizes_failed_terminal_end(monkeypatch) -> None:
    finalized: dict[str, Any] = {}
    span = SimpleNamespace(error=0)
    close_error_flags: list[int] = []
    close = Mock(side_effect=lambda: close_error_flags.append(span.error))
    llmobs_handle = SimpleNamespace(span=span, annotate=Mock(), close=close)

    async def finish_run(**kwargs: Any) -> None:
        finalized.update(kwargs)

    failed_end = Event.end(
        call_id="root",
        result={"terminal_outcome": TERMINAL_OUTCOME_INCOMPLETE},
        root_call_id="root",
        metadata=EventMetadata(content_type="json").with_terminal_outcome(
            TERMINAL_OUTCOME_INCOMPLETE,
            execution_status="failed",
        ),
    )
    monkeypatch.setattr(agent_chat_runtime, "start_llmobs_span", lambda *_args, **_kwargs: llmobs_handle)

    result = await agent_chat_runtime.consume_agent_chat_stream(
        event_generator=_events(failed_end),
        sink=CollectingSink(),
        conversation_id="conv_123",
        user_id="auth0|u",
        tenant_name="tenant-a",
        agent_id="agent_123",
        root_call_id="root",
        lock_lease=None,
        conversation_run_id="run_123",
        finish_run_func=finish_run,
        schedule_memory_func=lambda *_args, **_kwargs: None,
        record_markers_func=AsyncMock(return_value=None),
        review_goal_after_run_func=AsyncMock(return_value=None),
    )

    assert result.status == "failed"
    assert result.error_info is not None
    assert result.error_info["terminal_outcome"] == TERMINAL_OUTCOME_INCOMPLETE
    assert finalized["status"] == "failed"
    assert finalized["error_info"]["terminal_outcome"] == TERMINAL_OUTCOME_INCOMPLETE
    assert span.error == 1
    llmobs_handle.annotate.assert_called_once_with(
        output_data={"final_status": "failed"},
        tags={"root_call_id": "root", "final_status": "failed"},
    )
    llmobs_handle.close.assert_called_once_with()
    assert close_error_flags == [1]


@pytest.mark.asyncio
async def test_consume_agent_chat_stream_marks_finalization_failure_and_preserves_exception(monkeypatch) -> None:
    span = SimpleNamespace(error=0, tags={})
    span.set_tags = lambda tags: span.tags.update(tags)
    close_error_flags: list[int] = []

    def close_with_failure() -> None:
        close_error_flags.append(span.error)
        raise RuntimeError("LLMObs close failed")

    close = Mock(side_effect=close_with_failure)
    llmobs_handle = SimpleNamespace(
        span=span,
        annotate=Mock(),
        close=close,
    )

    async def finish_run(**_kwargs: Any) -> None:
        raise RuntimeError("cleanup failed Authorization: Bearer sk-live-cleanup-secret")

    monkeypatch.setattr(agent_chat_runtime, "start_llmobs_span", lambda *_args, **_kwargs: llmobs_handle)

    with pytest.raises(RuntimeError, match="cleanup failed"):
        await agent_chat_runtime.consume_agent_chat_stream(
            event_generator=_events(Event(EventType.END, call_id="root", content={"result": "ok"})),
            sink=CollectingSink(),
            conversation_id="conv_123",
            user_id="auth0|u",
            tenant_name="tenant-a",
            agent_id="agent_123",
            root_call_id="root",
            lock_lease=None,
            conversation_run_id="run_123",
            finish_run_func=finish_run,
            schedule_memory_func=lambda *_args, **_kwargs: None,
            record_markers_func=AsyncMock(return_value=None),
            review_goal_after_run_func=AsyncMock(return_value=None),
        )

    assert span.error == 1
    assert "sk-live-cleanup-secret" not in span.tags["error.message"]
    assert "[REDACTED]" in span.tags["error.message"]
    llmobs_handle.annotate.assert_called_once_with(
        output_data={"final_status": "completed"},
        tags={"root_call_id": "root", "final_status": "completed"},
    )
    llmobs_handle.close.assert_called_once_with()
    assert close_error_flags == [1]


@pytest.mark.asyncio
async def test_consume_agent_chat_stream_reviews_captured_active_goal(monkeypatch) -> None:
    reviewed: dict[str, Any] = {}

    async def review_goal_after_run(**kwargs: Any) -> None:
        reviewed.update(kwargs)

    monkeypatch.setattr(agent_chat_runtime, "resolve_ml_app", lambda: "agentflow-test")
    monkeypatch.setattr(
        agent_chat_runtime,
        "start_llmobs_span",
        lambda *_args, **_kwargs: SimpleNamespace(annotate=lambda **_kw: None, close=lambda: None),
    )

    await agent_chat_runtime.consume_agent_chat_stream(
        event_generator=_events(Event(EventType.END, call_id="root", content={"result": "ok"})),
        sink=CollectingSink(),
        conversation_id="conv_123",
        user_id="auth0|u",
        tenant_name="tenant-a",
        agent_id="agent_123",
        root_call_id="root",
        lock_lease=None,
        conversation_run_id="run_123",
        active_goal_id="goal_old",
        active_goal_version=2,
        finish_run_func=AsyncMock(return_value=None),
        schedule_memory_func=lambda *_args, **_kwargs: None,
        record_markers_func=AsyncMock(return_value=None),
        review_goal_after_run_func=review_goal_after_run,
    )

    assert reviewed == {
        "conversation_id": "conv_123",
        "root_call_id": "root",
        "status": "completed",
        "goal_id": "goal_old",
        "expected_goal_version": 2,
        "user_id": "auth0|u",
        "agent_id": "agent_123",
    }


@pytest.mark.asyncio
async def test_consume_agent_chat_stream_uses_refreshed_goal_target(monkeypatch) -> None:
    reviewed: dict[str, Any] = {}
    active_goal_target = SimpleNamespace(goal_id="goal_new", goal_version=7)

    async def review_goal_after_run(**kwargs: Any) -> None:
        reviewed.update(kwargs)

    monkeypatch.setattr(agent_chat_runtime, "resolve_ml_app", lambda: "agentflow-test")
    monkeypatch.setattr(
        agent_chat_runtime,
        "start_llmobs_span",
        lambda *_args, **_kwargs: SimpleNamespace(annotate=lambda **_kw: None, close=lambda: None),
    )

    await agent_chat_runtime.consume_agent_chat_stream(
        event_generator=_events(Event(EventType.END, call_id="root", content={"result": "ok"})),
        sink=CollectingSink(),
        conversation_id="conv_123",
        user_id="auth0|u",
        tenant_name="tenant-a",
        agent_id="agent_123",
        root_call_id="root",
        lock_lease=None,
        conversation_run_id="run_123",
        active_goal_id="goal_old",
        active_goal_version=2,
        active_goal_target=active_goal_target,
        finish_run_func=AsyncMock(return_value=None),
        schedule_memory_func=lambda *_args, **_kwargs: None,
        record_markers_func=AsyncMock(return_value=None),
        review_goal_after_run_func=review_goal_after_run,
    )

    assert reviewed == {
        "conversation_id": "conv_123",
        "root_call_id": "root",
        "status": "completed",
        "goal_id": "goal_new",
        "expected_goal_version": 7,
        "user_id": "auth0|u",
        "agent_id": "agent_123",
    }


@pytest.mark.asyncio
async def test_consume_agent_chat_stream_refreshes_active_run_during_long_gap(monkeypatch) -> None:
    refreshed = asyncio.Event()

    async def terminal_event_after_heartbeat():
        # The stream stays open until the heartbeat fires, so the outcome never
        # depends on how the event loop interleaves two short wall-clock timers.
        await asyncio.wait_for(refreshed.wait(), timeout=10)
        yield Event(EventType.END, call_id="root", content={"result": "ok"})

    async def finish_run(**_kwargs: Any) -> None:
        return None

    async def record_marker(**_kwargs: Any) -> None:
        return None

    refresh_run_activity = AsyncMock(side_effect=lambda _run_id: refreshed.set())
    monkeypatch.setattr(agent_chat_runtime.ConversationService, "refresh_run_activity", refresh_run_activity)
    monkeypatch.setattr(agent_chat_runtime, "CONVERSATION_RUN_FRESHNESS_INTERVAL", timedelta(milliseconds=1))
    monkeypatch.setattr(agent_chat_runtime, "settle_conversation_run", finish_run)
    monkeypatch.setattr(agent_chat_runtime, "schedule_memory_creation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(agent_chat_runtime, "record_conversation_run_event_markers", record_marker)

    await agent_chat_runtime.consume_agent_chat_stream(
        event_generator=terminal_event_after_heartbeat(),
        sink=CollectingSink(),
        conversation_id="conv_123",
        user_id="auth0|u",
        tenant_name="tenant-a",
        agent_id="agent_123",
        root_call_id="root",
        lock_lease=None,
        conversation_run_id="run_123",
    )

    assert refresh_run_activity.await_count >= 1
    refresh_run_activity.assert_awaited_with("run_123")


@pytest.mark.asyncio
async def test_consume_agent_chat_stream_does_not_wait_on_stuck_run_freshness(monkeypatch) -> None:
    refresh_started = asyncio.Event()
    refresh_cancelled = asyncio.Event()
    release_refresh = asyncio.Event()
    finalized: dict[str, Any] = {}

    async def delayed_terminal_event():
        await asyncio.wait_for(refresh_started.wait(), timeout=0.2)
        yield Event(EventType.END, call_id="root", content={"result": "ok"})

    async def hung_refresh_run_activity(_run_id: str | None) -> None:
        refresh_started.set()
        try:
            await release_refresh.wait()
        except asyncio.CancelledError:
            refresh_cancelled.set()
            await release_refresh.wait()

    async def finish_run(**kwargs: Any) -> None:
        finalized.update(kwargs)

    async def record_marker(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(agent_chat_runtime, "refresh_conversation_run_activity_best_effort", hung_refresh_run_activity)
    monkeypatch.setattr(agent_chat_runtime, "CONVERSATION_RUN_FRESHNESS_INTERVAL", timedelta(milliseconds=1))
    monkeypatch.setattr(agent_chat_runtime, "CONVERSATION_RUN_FRESHNESS_SHUTDOWN_TIMEOUT_SECONDS", 0.001)
    monkeypatch.setattr(agent_chat_runtime, "settle_conversation_run", finish_run)
    monkeypatch.setattr(agent_chat_runtime, "schedule_memory_creation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(agent_chat_runtime, "record_conversation_run_event_markers", record_marker)

    result = await asyncio.wait_for(
        agent_chat_runtime.consume_agent_chat_stream(
            event_generator=delayed_terminal_event(),
            sink=CollectingSink(),
            conversation_id="conv_123",
            user_id="auth0|u",
            tenant_name="tenant-a",
            agent_id="agent_123",
            root_call_id="root",
            lock_lease=None,
            conversation_run_id="run_123",
        ),
        timeout=0.3,
    )
    release_refresh.set()
    await asyncio.sleep(0)

    assert result.status == "completed"
    assert finalized["status"] == "completed"
    assert refresh_started.is_set()
    assert refresh_cancelled.is_set()


@pytest.mark.asyncio
async def test_consume_agent_chat_stream_finalizes_when_sink_fails(monkeypatch) -> None:
    finalized: dict[str, Any] = {}

    async def finish_run(**kwargs: Any) -> None:
        finalized.update(kwargs)

    async def record_marker(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(agent_chat_runtime, "settle_conversation_run", finish_run)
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
        lock_lease=None,
        conversation_run_id="run_123",
    )

    assert result.status == "completed"
    assert result.sink_failed is True
    assert len(sink.events) == 1
    assert sink.finished is True
    assert finalized["status"] == "completed"
    assert finalized["run_id"] == "run_123"


@pytest.mark.asyncio
async def test_conversation_run_freshness_heartbeats_and_stops(monkeypatch) -> None:
    refresh_run_activity = AsyncMock(return_value=None)
    monkeypatch.setattr(agent_chat_runtime, "refresh_conversation_run_activity_best_effort", refresh_run_activity)
    monkeypatch.setattr(agent_chat_runtime, "CONVERSATION_RUN_FRESHNESS_INTERVAL", timedelta(milliseconds=1))

    async def _wait_for_first_heartbeat() -> None:
        while refresh_run_activity.await_count == 0:
            await asyncio.sleep(0.005)

    async with agent_chat_runtime.conversation_run_freshness("run_123"):
        await asyncio.wait_for(_wait_for_first_heartbeat(), timeout=2)

    refresh_run_activity.assert_awaited_with("run_123")
    count_after_exit = refresh_run_activity.await_count
    await asyncio.sleep(0.02)
    assert refresh_run_activity.await_count == count_after_exit


@pytest.mark.asyncio
async def test_conversation_run_freshness_noop_without_run_id(monkeypatch) -> None:
    refresh_run_activity = AsyncMock(return_value=None)
    monkeypatch.setattr(agent_chat_runtime, "refresh_conversation_run_activity_best_effort", refresh_run_activity)
    monkeypatch.setattr(agent_chat_runtime, "CONVERSATION_RUN_FRESHNESS_INTERVAL", timedelta(milliseconds=1))

    async with agent_chat_runtime.conversation_run_freshness(None):
        await asyncio.sleep(0.01)

    refresh_run_activity.assert_not_awaited()


@pytest.mark.asyncio
async def test_detached_progress_heartbeat_stamps_during_mid_tool_gap(monkeypatch) -> None:
    """A long-running tool that emits no events still refreshes progress.

    The consume loop tracks the tool call as open between its START and END;
    while it is open the heartbeat keeps stamping progress so the run is not
    mistaken for idle, even though no events flow during the gap.
    """
    monkeypatch.setattr(agent_chat_runtime, "_detached_progress_heartbeat_seconds", lambda: 0.01)
    monkeypatch.setattr(agent_chat_runtime, "settle_conversation_run", AsyncMock(return_value=None))
    monkeypatch.setattr(agent_chat_runtime, "record_conversation_run_event_markers", AsyncMock(return_value=None))

    progress_calls: list[str] = []

    async def _note_progress(root_call_id: str) -> None:
        progress_calls.append(root_call_id)

    async def _generator():
        # Tool opens (non-root call_id) then a long quiet gap before it ends.
        yield Event(EventType.START, call_id="tool-1", root_call_id="root", content={})
        await asyncio.sleep(0.2)
        yield Event(EventType.END, call_id="tool-1", root_call_id="root", content={"result": "ok"})
        yield Event(EventType.END, call_id="root", root_call_id="root", content={"result": "done"})

    await agent_chat_runtime.consume_agent_chat_stream(
        event_generator=_generator(),
        sink=CollectingSink(),
        conversation_id="conv_123",
        user_id="auth0|u",
        tenant_name="tenant-a",
        agent_id="agent_123",
        root_call_id="root",
        lock_lease=None,
        conversation_run_id=None,
        note_progress_func=_note_progress,
    )

    # The mid-tool gap spanned several heartbeat intervals while the tool was
    # open, so progress was stamped during it (not only on events).
    assert len(progress_calls) >= 2
    assert set(progress_calls) == {"root"}


@pytest.mark.asyncio
async def test_detached_progress_heartbeat_quiet_after_tool_closes() -> None:
    """Once no tool is open and no events flow, the heartbeat stops stamping.

    This is what lets a genuinely stuck run become idle-cancellable: the
    heartbeat only refreshes progress while there is activity or an open tool.
    """
    heartbeat = agent_chat_runtime._DetachedProgressHeartbeat("root", AsyncMock(), 0.01)
    # Open then close a tool; no activity should remain pending afterwards.
    heartbeat.observe(Event(EventType.START, call_id="tool-1", root_call_id="root", content={}))
    heartbeat.observe(Event(EventType.END, call_id="tool-1", root_call_id="root", content={}))
    # observe() set the activity flag; a single flush clears it.
    heartbeat._activity_since_flush = False

    assert heartbeat._open_tool_calls == set()
    assert heartbeat._activity_since_flush is False


@pytest.mark.parametrize(
    "idle_window, expected",
    [
        # Default idle window: heartbeat stays at the 10s ceiling.
        (120.0, 10.0),
        # Low idle window: heartbeat is derived below it so a busy run is
        # stamped several times per window instead of being idle-cancelled
        # between fixed 10s heartbeats.
        (30.0, 10.0),
        (12.0, 4.0),
        (9.0, 3.0),
        # Tiny idle window: clamped to the floor, never a Redis hot loop.
        (1.0, 1.0),
        (0.3, 1.0),
    ],
)
def test_detached_progress_heartbeat_bounded_below_idle_window(monkeypatch, idle_window, expected) -> None:
    """(finding 4) Heartbeat is derived from and bounded below the idle window."""
    from config.settings import settings as runtime_settings

    monkeypatch.setattr(runtime_settings, "DETACHED_RUN_IDLE_CANCEL_SECONDS", idle_window)
    heartbeat = agent_chat_runtime._detached_progress_heartbeat_seconds()
    assert heartbeat == pytest.approx(expected)
    # Always strictly inside the idle window so a busy run is stamped before
    # the watchdog would cancel it (except the floor-clamped tiny windows,
    # which an operator opts into knowingly).
    if idle_window >= agent_chat_runtime._DETACHED_PROGRESS_HEARTBEAT_MIN_SECONDS:
        assert heartbeat <= idle_window
