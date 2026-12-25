from datetime import datetime, timedelta, timezone
import os
import time
import types
from unittest.mock import AsyncMock

import pytest

from agentflow_core.app.endpoints.conversation_views import _build_timeline_from_parts, _timeline_approval_states
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.database.base import ConversationPartData, ConversationRunData
from agentflow_core.models.approval_models import ApprovalRequest, ApprovalStatus
from agentflow_core.utils.datetime_utils import utc_now_aware
from tests.utils.approval_artifacts import install_approval_artifact_store


def _part(part_type: str, seq: int, **kwargs) -> ConversationPartData:
    return ConversationPartData(
        id=kwargs.pop("part_id", f"p_{seq}"),
        conversation_id="conv_test",
        part_type=part_type,
        seq=seq,
        content=kwargs.pop("content", None),
        started_at=kwargs.pop("started_at", utc_now_aware()),
        **kwargs,
    )


def _metric(call_id: str):
    return types.SimpleNamespace(
        id="m1",
        call_id=call_id,
        conversation_id="conv_test",
        total_cost=0.1,
        duration_ms=1200,
        timestamp=utc_now_aware(),
        custom_metrics={
            "primary_model": "openai/gpt-5.4",
            "primary_total_tokens": 123,
            "primary_context_window_size": 128000,
            "primary_context_usage_percentage": 0.7,
        },
    )


@pytest.mark.parametrize("count", [1, 25])
async def test_timeline_recovers_durable_approval_outcomes_when_the_stream_never_emitted_them(monkeypatch, count):
    install_approval_artifact_store(monkeypatch)
    parts = [_part("user", 0, content="Search"), _part("agent_text", 1, content="Checking", call_id="root")]
    approvals = []
    statuses = list(ApprovalStatus)
    for index in range(count):
        call_id = f"tool_{index}"
        request = ApprovalRequest(
            id=f"approval_{index}",
            tool_id="search",
            tool_name="search",
            arguments={},
            conversation_id="conv_test",
            call_id=call_id,
            user_id="user_1",
            status=statuses[index % len(statuses)],
            timeout_seconds=30,
        )
        approvals.append(request)
        await ArtifactService.create_approval_artifact(request)
        if request.status != ApprovalStatus.PENDING:
            await ArtifactService.update_approval_artifact_state(
                request.id,
                {
                    "response_time_seconds": 9999,
                    "responded_at": (request.timestamp + timedelta(seconds=1.25)).isoformat(),
                },
            )
        parts.extend(
            [
                _part(
                    "tool_request",
                    2 + index * 2,
                    call_id=call_id,
                    parent_call_id="root",
                    root_call_id="root",
                    tool_name="search",
                    status="running",
                ),
                _part(
                    "agent_text",
                    3 + index * 2,
                    content="",
                    call_id=call_id,
                    parent_call_id=call_id,
                    root_call_id="root",
                    extra_metadata={
                        "interaction_event_type": "approval_required",
                        "interaction_payload": {"id": request.id, "tool_name": "search"},
                    },
                ),
            ]
        )
    load = AsyncMock(wraps=ArtifactService.get_artifacts_by_type)
    monkeypatch.setattr(ArtifactService, "get_artifacts_by_type", load)
    states = await _timeline_approval_states("conv_test", parts)
    messages = _build_timeline_from_parts(parts=parts, metrics=[_metric("root")], approval_states=states)
    projected = [
        event
        for message in messages
        for event in message.get("unifiedEvents", [])
        if event["type"] == "approval_required"
    ]
    assert {event["content"]["id"]: event["metadata"]["approval_status"] for event in projected} == {
        request.id: request.status.value for request in approvals
    }
    assert all(
        event["metadata"].get("approval_wait_ms")
        == (
            None
            if event["metadata"]["approval_status"] in {"pending", "orphaned"}
            else 30000
            if event["metadata"]["approval_status"] == "timeout"
            else 1250
        )
        for event in projected
    )
    load.assert_awaited_once_with("approval_request", conversation_id="conv_test")


@pytest.mark.parametrize(
    ("status", "decision_seconds", "tool_end", "root_end", "expected_ms", "root_status"),
    [
        (ApprovalStatus.ORPHANED, 21600, 90, 120, 90000, "cancelled"),
        (ApprovalStatus.CANCELLED, 21600, None, 120, 120000, "cancelled"),
        (ApprovalStatus.TIMEOUT, 21600, None, None, 30000, "cancelled"),
        (ApprovalStatus.APPROVED, 12, 90, 120, 12000, "cancelled"),
        (ApprovalStatus.DENIED, 12, None, None, 12000, "cancelled"),
        (ApprovalStatus.APPROVED, 0, None, None, 0, "cancelled"),
        (ApprovalStatus.APPROVED, -1, None, None, None, "cancelled"),
        (ApprovalStatus.ORPHANED, 21600, -1, None, None, "cancelled"),
        (ApprovalStatus.ORPHANED, 21600, None, None, None, "cancelled"),
        (ApprovalStatus.CANCELLED, None, None, None, None, "cancelled"),
        (ApprovalStatus.ORPHANED, 21600, None, -5, None, "failed_partial"),
        (ApprovalStatus.ORPHANED, 21600, None, 120, None, "completed"),
        (ApprovalStatus.ORPHANED, 21600, None, 120, 120000, "run_failed"),
        (ApprovalStatus.ORPHANED, 21600, None, 120, None, "run_recovered"),
    ],
)
async def test_approval_duration_uses_actual_end_not_cleanup_or_run_duration(
    monkeypatch, status, decision_seconds, tool_end, root_end, expected_ms, root_status
):
    install_approval_artifact_store(monkeypatch)
    requested_at = datetime(2026, 11, 16, tzinfo=timezone.utc)
    request = ApprovalRequest(
        id="timed-approval",
        tool_id="search",
        tool_name="search",
        arguments={},
        conversation_id="conv_test",
        call_id="tool",
        user_id="user_1",
        timestamp=requested_at,
        timeout_seconds=30 if status == ApprovalStatus.TIMEOUT else None,
    )
    await ArtifactService.create_approval_artifact(request)
    state = {"status": status.value, "response_time_seconds": 21600.0}
    if decision_seconds is not None:
        state["responded_at"] = (requested_at + timedelta(seconds=decision_seconds)).isoformat()
    await ArtifactService.update_approval_artifact_state(request.id, state)

    # PostgreSQL execution timestamps are naive UTC; approval timestamps are aware UTC.
    def ended(seconds):
        return None if seconds is None else (requested_at + timedelta(seconds=seconds)).replace(tzinfo=None)

    parts = [
        _part("user", 0, content="Search"),
        _part(
            "agent_text",
            1,
            content="Checking",
            call_id="root",
            status=root_status if root_end is not None and not root_status.startswith("run_") else "running",
            completed_at=ended(root_end),
            started_at=ended(-600),
        ),
        _part(
            "tool_request",
            3,
            call_id="tool",
            parent_call_id="root",
            root_call_id="root",
            tool_name="search",
            status="cancelled" if tool_end is not None else "running",
            completed_at=ended(tool_end),
            started_at=ended(-10),
        ),
        _part(
            "agent_text",
            4,
            call_id="tool",
            parent_call_id="tool",
            root_call_id="root",
            started_at=ended(0),
            extra_metadata={
                "interaction_event_type": "approval_required",
                "interaction_payload": {"id": request.id, "tool_name": "search"},
            },
        ),
    ]
    states = await _timeline_approval_states("conv_test", parts)
    runs = (
        [
            ConversationRunData(
                id="run",
                conversation_id="conv_test",
                root_call_id="root",
                status="failed",
                metadata={"orphan_recovered": True} if root_status == "run_recovered" else {},
                started_at=requested_at - timedelta(minutes=10),
                updated_at=requested_at + timedelta(seconds=120),
                completed_at=requested_at + timedelta(seconds=120),
            )
        ]
        if root_status.startswith("run_")
        else []
    )
    messages = _build_timeline_from_parts(parts=parts, metrics=[_metric("root")], approval_states=states, runs=runs)
    event = next(
        event
        for message in messages
        for event in message.get("unifiedEvents", [])
        if event["type"] == "approval_required"
    )
    assert event["metadata"]["approval_status"] == status.value
    if expected_ms is None:
        assert "approval_wait_ms" not in event["metadata"]
    else:
        assert event["metadata"]["approval_wait_ms"] == expected_ms


def test_timeline_projects_async_tool_approval_event():
    parts = [
        _part("user", 0, content="Send this email"),
        _part("agent_text", 1, content="Starting background send.", call_id="a1"),
        _part(
            "tool_request",
            2,
            call_id="t1",
            parent_call_id="a1",
            root_call_id="a1",
            tool_name="sendEmail",
            status="running",
            input_data={"to": "x@example.com", "blocking": False},
        ),
        _part(
            "agent_text",
            3,
            content="",
            call_id="t1",
            parent_call_id="t1",
            root_call_id="a1",
            extra_metadata={
                "interaction_event_type": "approval_required",
                "interaction_payload": {
                    "id": "appr_1",
                    "tool_name": "sendEmail",
                    "arguments": {"to": "x@example.com"},
                },
                "background": True,
            },
        ),
    ]

    messages = _build_timeline_from_parts(parts=parts, metrics=[_metric("a1")], attachments=None)
    assistant_messages = [m for m in messages if m.get("role") == "assistant"]
    assert assistant_messages, "Expected assistant message in timeline output"
    events = assistant_messages[0].get("unifiedEvents") or []
    approval_events = [e for e in events if e.get("type") == "approval_required"]
    assert approval_events, "Expected approval_required event from persisted background approval state"
    start_events = [e for e in events if e.get("type") == "start" and e.get("call_id") == "t1"]
    assert start_events, "Expected tool start event"
    assert start_events[0].get("metadata", {}).get("non_blocking") is True


def test_timeline_rehydrates_trace_phase_rows_as_hidden_phase_events():
    started = datetime(2026, 6, 22, 12, 0, 0, tzinfo=timezone.utc)
    completed = datetime(2026, 6, 22, 12, 0, 2, 500000, tzinfo=timezone.utc)
    parts = [
        _part("user", 0, content="Summarize my tasks"),
        _part("agent_text", 1, content="Here are your tasks.", call_id="a_trace"),
        _part(
            "phase_request",
            2,
            call_id="a_trace:phase:2:stream_model_response",
            parent_call_id="a_trace",
            root_call_id="a_trace",
            tool_name="stream_model_response",
            status="completed",
            input_data={"model": "openai/gpt-5.4"},
            started_at=started,
            completed_at=completed,
            duration_ms=2500,
            display_metadata={
                "label": "Stream model response",
                "display_name": "Stream model response",
                "content_type": "json",
                "show_in_timeline": False,
                "show_in_panel": False,
            },
            extra_metadata={
                "trace_phase": True,
                "phase_name": "stream_model_response",
                "role": "phase",
                "call_type": "phase",
                "executable_type": "phase",
                "executable_name": "stream_model_response",
                "label": "Stream model response",
            },
        ),
        _part(
            "phase_response",
            3,
            part_id="a_trace:phase:2:stream_model_response__response",
            call_id="a_trace:phase:2:stream_model_response",
            parent_call_id="a_trace",
            root_call_id="a_trace",
            tool_name="stream_model_response",
            status="completed",
            output_data={"result": {"tool_call_count": 1}, "duration": 2.5, "success": True},
            completed_at=completed,
            duration_ms=2500,
            extra_metadata={
                "trace_phase": True,
                "phase_name": "stream_model_response",
                "role": "phase",
                "call_type": "phase",
                "executable_type": "phase",
                "executable_name": "stream_model_response",
                "label": "Stream model response",
            },
        ),
    ]

    messages = _build_timeline_from_parts(parts=parts, metrics=[_metric("a_trace")], attachments=None)
    assistant = next(m for m in messages if m.get("role") == "assistant")
    events = assistant.get("unifiedEvents") or []

    phase_start = next(
        e for e in events if e.get("type") == "start" and e.get("call_id") == "a_trace:phase:2:stream_model_response"
    )
    phase_end = next(
        e for e in events if e.get("type") == "end" and e.get("call_id") == "a_trace:phase:2:stream_model_response"
    )

    assert phase_start["call_type"] == "phase"
    assert phase_start["metadata"]["show_in_timeline"] is False
    assert phase_start["metadata"]["display_name"] == "Stream model response"
    assert phase_start["metadata"]["trace_phase"] is True
    assert phase_start["metadata"]["phase_name"] == "stream_model_response"
    assert phase_end["call_type"] == "phase"
    assert phase_end["display_config"]["duration_ms"] == 2500
    assert phase_end["metadata"]["trace_phase"] is True
    assert phase_end["metadata"]["phase_name"] == "stream_model_response"


def test_timeline_requires_phase_name_for_trace_phase_metadata():
    started = datetime(2026, 6, 22, 12, 0, 0, tzinfo=timezone.utc)
    completed = datetime(2026, 6, 22, 12, 0, 1, tzinfo=timezone.utc)
    parts = [
        _part("user", 0, content="Summarize my tasks"),
        _part("agent_text", 1, content="Here are your tasks.", call_id="a_trace"),
        _part(
            "phase_request",
            2,
            call_id="a_trace:phase:2:stream_model_response",
            parent_call_id="a_trace",
            root_call_id="a_trace",
            tool_name="stream_model_response",
            status="completed",
            started_at=started,
            completed_at=completed,
            duration_ms=1000,
            display_metadata={
                "display_name": "Stream model response",
                "content_type": "json",
                "show_in_timeline": False,
                "show_in_panel": False,
            },
            extra_metadata={
                "trace_phase": True,
                "call_type": "phase",
            },
        ),
        _part(
            "phase_response",
            3,
            part_id="a_trace:phase:2:stream_model_response__response",
            call_id="a_trace:phase:2:stream_model_response",
            parent_call_id="a_trace",
            root_call_id="a_trace",
            tool_name="stream_model_response",
            status="completed",
            output_data={"result": {}, "duration": 1, "success": True},
            completed_at=completed,
            duration_ms=1000,
            extra_metadata={
                "trace_phase": True,
                "call_type": "phase",
            },
        ),
    ]

    messages = _build_timeline_from_parts(parts=parts, metrics=[_metric("a_trace")], attachments=None)
    assistant = next(m for m in messages if m.get("role") == "assistant")
    events = assistant.get("unifiedEvents") or []

    phase_start = next(
        e for e in events if e.get("type") == "start" and e.get("call_id") == "a_trace:phase:2:stream_model_response"
    )
    phase_end = next(
        e for e in events if e.get("type") == "end" and e.get("call_id") == "a_trace:phase:2:stream_model_response"
    )

    assert phase_start["call_type"] == "phase"
    assert "trace_phase" not in phase_start["metadata"]
    assert "phase_name" not in phase_start["metadata"]
    assert phase_end["call_type"] == "phase"
    assert "trace_phase" not in phase_end["metadata"]
    assert "phase_name" not in phase_end["metadata"]


def test_timeline_root_agent_bounds_include_trace_phase_rows_before_text():
    phase_started = datetime(2026, 6, 22, 12, 0, 0, tzinfo=timezone.utc)
    phase_completed = datetime(2026, 6, 22, 12, 0, 4, tzinfo=timezone.utc)
    text_started = datetime(2026, 6, 22, 12, 0, 5, tzinfo=timezone.utc)
    text_completed = datetime(2026, 6, 22, 12, 0, 6, tzinfo=timezone.utc)
    parts = [
        _part("user", 0, content="Summarize my tasks"),
        _part(
            "agent_text",
            10,
            content="Here are your tasks.",
            call_id="a_trace",
            started_at=text_started,
            completed_at=text_completed,
        ),
        _part(
            "phase_request",
            2,
            call_id="a_trace:phase:2:open_provider_stream",
            parent_call_id="a_trace",
            root_call_id="a_trace",
            tool_name="open_provider_stream",
            status="completed",
            started_at=phase_started,
            completed_at=phase_completed,
            duration_ms=4000,
            display_metadata={
                "display_name": "Build model request",
                "content_type": "json",
                "show_in_timeline": False,
                "show_in_panel": False,
            },
        ),
        _part(
            "phase_response",
            3,
            part_id="a_trace:phase:2:open_provider_stream__response",
            call_id="a_trace:phase:2:open_provider_stream",
            parent_call_id="a_trace",
            root_call_id="a_trace",
            tool_name="open_provider_stream",
            status="completed",
            output_data={"result": {"message_count": 4}, "duration": 4, "success": True},
            completed_at=phase_completed,
            duration_ms=4000,
        ),
    ]

    messages = _build_timeline_from_parts(parts=parts, metrics=[_metric("a_trace")], attachments=None)
    assistant = next(m for m in messages if m.get("role") == "assistant")
    events = assistant.get("unifiedEvents") or []
    root_start = next(e for e in events if e.get("type") == "start" and e.get("call_id") == "a_trace")
    root_end = next(e for e in events if e.get("type") == "end" and e.get("call_id") == "a_trace")

    assert root_start["timestamp"] == phase_started.isoformat()
    assert root_end["timestamp"] == text_completed.isoformat()
    assert root_end["display_config"]["duration_ms"] == 6000


def test_timeline_projects_nested_tool_approval_into_main_timeline():
    parts = [
        _part("user", 0, content="Send the customer update"),
        _part("agent_text", 1, content="Checking the send workflow.", call_id="a_root"),
        _part(
            "sub_agent_request",
            2,
            call_id="sub_1",
            parent_call_id="a_root",
            root_call_id="a_root",
            tool_name="CommunicationsAgent",
            status="running",
            input_data={"message": "Draft and send the update"},
        ),
        _part(
            "tool_request",
            3,
            call_id="tool_nested",
            parent_call_id="sub_1",
            root_call_id="a_root",
            tool_name="sendEmail",
            status="running",
            input_data={"to": "x@example.com", "blocking": False},
        ),
        _part(
            "agent_text",
            4,
            content="",
            call_id="tool_nested",
            parent_call_id="tool_nested",
            root_call_id="a_root",
            extra_metadata={
                "interaction_event_type": "approval_required",
                "interaction_payload": {
                    "id": "appr_nested_1",
                    "tool_name": "sendEmail",
                    "arguments": {"to": "x@example.com"},
                },
            },
        ),
        _part(
            "sub_agent_response",
            5,
            part_id="sub_1__response",
            call_id="sub_1",
            parent_call_id="a_root",
            root_call_id="a_root",
            tool_name="CommunicationsAgent",
            status="completed",
            completed_at=utc_now_aware(),
        ),
        _part("agent_text", 6, content="Waiting for your approval.", call_id="a_root"),
    ]

    messages = _build_timeline_from_parts(parts=parts, metrics=[_metric("a_root")], attachments=None)
    assistant_messages = [m for m in messages if m.get("role") == "assistant"]
    assert len(assistant_messages) == 1

    events = assistant_messages[0].get("unifiedEvents") or []
    approval_event = next(e for e in events if e.get("type") == "approval_required")
    assert approval_event["call_id"] == "tool_nested"
    assert approval_event["root_call_id"] == "a_root"

    nested_tool_start = next(e for e in events if e.get("type") == "start" and e.get("call_id") == "tool_nested")
    assert nested_tool_start.get("call_type") == "tool"


def test_timeline_projects_parent_sub_agent_messages_inside_sub_agent_container():
    parts = [
        _part("user", 0, content="Research this account"),
        _part("agent_text", 1, content="I'll delegate the research.", call_id="a_root"),
        _part(
            "sub_agent_request",
            2,
            call_id="sub_1",
            parent_call_id="a_root",
            root_call_id="a_root",
            tool_name="ResearchAgent",
            status="running",
            input_data={"message": "Research the account"},
        ),
        _part(
            "agent_text",
            3,
            content="I started with the account notes.",
            call_id="sub_1",
            parent_call_id="sub_1",
            root_call_id="a_root",
        ),
        _part(
            "user",
            4,
            content="Please focus on renewal risk.",
            parent_call_id="sub_1",
            root_call_id="a_root",
            extra_metadata={
                "injected": True,
                "source": "parent_agent",
                "source_agent_name": "MainAgent",
            },
        ),
        _part(
            "agent_text",
            5,
            content="Got it, checking renewal risk now.",
            call_id="sub_1",
            parent_call_id="sub_1",
            root_call_id="a_root",
        ),
        _part(
            "sub_agent_response",
            6,
            part_id="sub_1__response",
            call_id="sub_1",
            parent_call_id="a_root",
            root_call_id="a_root",
            tool_name="ResearchAgent",
            status="completed",
            completed_at=utc_now_aware(),
        ),
        _part("agent_text", 7, content="The research is complete.", call_id="a_root"),
    ]

    messages = _build_timeline_from_parts(parts=parts, metrics=[_metric("a_root")], attachments=None)
    assistant_messages = [m for m in messages if m.get("role") == "assistant"]
    assert len(assistant_messages) == 1

    events = assistant_messages[0].get("unifiedEvents") or []
    injected_event = next(e for e in events if e.get("role") == "injected_user")
    assert injected_event["type"] == "message"
    assert injected_event["call_id"] == "sub_1"
    assert injected_event["content"] == "Please focus on renewal risk."
    assert injected_event["metadata"] == {
        "source": "parent_agent",
        "source_agent_name": "MainAgent",
        "injected": True,
    }

    sub_agent_reply = next(e for e in events if e.get("content") == "Got it, checking renewal risk now.")
    assert injected_event["seq"] < sub_agent_reply["seq"]


def test_timeline_keeps_cancelled_root_assistant_turn_without_content():
    parts = [
        _part("user", 0, content="Do the thing"),
        _part("agent_text", 1, content="", call_id="a_cancel", status="cancelled"),
    ]

    messages = _build_timeline_from_parts(parts=parts, metrics=[_metric("a_cancel")], attachments=None)
    assistant_messages = [m for m in messages if m.get("role") == "assistant"]
    assert len(assistant_messages) == 1

    events = assistant_messages[0].get("unifiedEvents") or []
    root_end_events = [
        e for e in events if e.get("type") == "end" and not e.get("parent_call_id") and e.get("call_id") == "a_cancel"
    ]
    assert len(root_end_events) == 1
    end_event = root_end_events[0]
    assert end_event.get("metadata", {}).get("display_name") == "Cancelled"
    assert end_event.get("metadata", {}).get("execution_status") == "cancelled"
    assert end_event.get("content", {}).get("cancelled") is True


@pytest.mark.parametrize("status", ["queued", "running", "waiting_for_user"])
def test_timeline_does_not_warn_for_missing_metrics_while_root_run_is_open(monkeypatch, status):
    warnings: list[str] = []
    started_at = utc_now_aware()
    parts = [
        _part("user", 0, part_id="message_open", content="Do the thing", started_at=started_at),
        _part("agent_text", 1, content="Working on it.", call_id="agent_open", started_at=started_at),
    ]
    run = ConversationRunData(
        id="run_open",
        conversation_id="conv_test",
        message_id="message_open",
        root_call_id="agent_open",
        status=status,
        started_at=started_at,
        updated_at=started_at,
    )
    monkeypatch.setattr(
        "agentflow_core.app.conversations.timeline_service.logger.warning",
        lambda message, **_kwargs: warnings.append(str(message)),
    )

    messages = _build_timeline_from_parts(parts=parts, metrics=[], runs=[run])

    assistant_message = next(message for message in messages if message.get("role") == "assistant")
    assert assistant_message["metadata"] == {"root_call_id": "agent_open"}
    assert warnings == []


def test_timeline_warns_for_missing_metrics_after_root_run_is_terminal(monkeypatch):
    warnings: list[tuple[str, dict]] = []
    started_at = utc_now_aware()
    parts = [
        _part("user", 0, part_id="message_complete", content="Do the thing", started_at=started_at),
        _part("agent_text", 1, content="Done.", call_id="agent_complete", started_at=started_at),
    ]
    run = ConversationRunData(
        id="run_complete",
        conversation_id="conv_test",
        message_id="message_complete",
        root_call_id="agent_complete",
        status="completed",
        started_at=started_at,
        updated_at=started_at,
        completed_at=started_at,
    )
    monkeypatch.setattr(
        "agentflow_core.app.conversations.timeline_service.logger.warning",
        lambda message, **kwargs: warnings.append((str(message), kwargs)),
    )

    _build_timeline_from_parts(parts=parts, metrics=[], runs=[run])

    assert warnings == [
        (
            "Missing execution metric for assistant turn",
            {
                "event": "timeline.execution_metric.missing",
                "data": {
                    "root_call_id": "agent_complete",
                    "error_type": "ValueError",
                    "error": "Missing execution metric for assistant message metadata (call_id=agent_complete)",
                },
            },
        )
    ]


def test_timeline_marks_rehydrated_root_error_assistant_message(monkeypatch):
    warnings: list[str] = []

    def record_warning(message: str) -> None:
        warnings.append(str(message))

    monkeypatch.setattr(
        "agentflow_core.app.conversations.timeline_service.logger.warning",
        record_warning,
    )

    parts = [
        _part("user", 0, content="Do the thing"),
        _part(
            "agent_text",
            1,
            content="**Error**: Raw backend failure details",
            call_id="a_error",
            extra_metadata={
                "is_error": True,
                "error_type": "RuntimeError",
                "error_message": "Raw backend failure details",
            },
        ),
    ]

    messages = _build_timeline_from_parts(parts=parts, metrics=[], attachments=None)
    assistant_messages = [m for m in messages if m.get("role") == "assistant"]
    assert len(assistant_messages) == 1

    assistant_message = assistant_messages[0]
    assert assistant_message.get("metadata", {}).get("is_error") is True
    assert assistant_message.get("metadata", {}).get("error_type") == "RuntimeError"
    assert assistant_message.get("metadata", {}).get("error_message") == "Raw backend failure details"
    assert not any("Missing execution metric" in warning for warning in warnings)


def test_timeline_attaches_hidden_trace_phases_to_failed_error_message():
    phase_started = datetime(2026, 6, 22, 12, 0, 0, tzinfo=timezone.utc)
    phase_completed = datetime(2026, 6, 22, 12, 0, 1, 500000, tzinfo=timezone.utc)
    parts = [
        _part("user", 0, content="Summarize my tasks"),
        _part(
            "phase_request",
            1,
            call_id="a_failed:phase:1:prepare_model_stream",
            parent_call_id="a_failed",
            root_call_id="a_failed",
            tool_name="prepare_model_stream",
            status="completed",
            input_data={"model": "openai/gpt-5.4"},
            started_at=phase_started,
            display_metadata={
                "display_name": "Prepare model stream",
                "content_type": "json",
                "show_in_timeline": False,
                "show_in_panel": False,
            },
            extra_metadata={
                "trace_phase": True,
                "phase_name": "prepare_model_stream",
                "role": "phase",
                "call_type": "phase",
                "executable_type": "phase",
                "executable_name": "prepare_model_stream",
            },
        ),
        _part(
            "phase_response",
            2,
            part_id="a_failed:phase:1:prepare_model_stream__response",
            call_id="a_failed:phase:1:prepare_model_stream",
            parent_call_id="a_failed",
            root_call_id="a_failed",
            tool_name="prepare_model_stream",
            status="completed",
            output_data={"duration": 1.5, "success": True},
            completed_at=phase_completed,
            duration_ms=1500,
            extra_metadata={
                "trace_phase": True,
                "phase_name": "prepare_model_stream",
                "role": "phase",
                "call_type": "phase",
                "executable_type": "phase",
                "executable_name": "prepare_model_stream",
            },
        ),
        _part(
            "agent_text",
            3,
            content="**Error**: Agent run failed.",
            call_id="a_failed",
            root_call_id="a_failed",
            extra_metadata={
                "is_error": True,
                "error_type": "LLMEmptyResponseError",
                "error_message": "LLM returned neither content nor tool calls.",
            },
        ),
    ]

    messages = _build_timeline_from_parts(parts=parts, metrics=[], attachments=None)
    assistant = next(m for m in messages if m.get("role") == "assistant")
    events = assistant.get("unifiedEvents") or []

    phase_events = [event for event in events if event.get("call_id") == "a_failed:phase:1:prepare_model_stream"]
    assert {event["type"] for event in phase_events} == {"start", "end"}
    assert all(event["metadata"]["trace_phase"] is True for event in phase_events)
    assert all(event["metadata"]["show_in_timeline"] is False for event in phase_events if event["type"] == "start")
    assert assistant["metadata"]["is_error"] is True


def test_timeline_projects_ui_hidden_user_part_as_event():
    parts = [
        _part(
            "user",
            0,
            content="synthetic follow-up prompt",
            extra_metadata={
                "ui_hidden": True,
                "trigger_type": "artifact_action_follow_up",
                "trigger_display": "Automation: create",
            },
        ),
        _part("agent_text", 1, content="Waking up now.", call_id="a_event"),
    ]

    messages = _build_timeline_from_parts(parts=parts, metrics=[_metric("a_event")], attachments=None)
    assert len(messages) == 2

    event_message = messages[0]
    assert event_message.get("type") == "event"
    assert event_message.get("role") == "event"
    assert event_message.get("content") == "Automation: create"
    assert event_message.get("metadata", {}).get("trigger_type") == "artifact_action_follow_up"

    assistant_message = messages[1]
    assert assistant_message.get("type") == "message"
    assert assistant_message.get("role") == "assistant"


def test_timeline_projects_user_cancellation_system_event_as_event_row():
    """Smoke test: a ``system_event`` row written by ``POST /cancel/...`` with
    ``extra_metadata.trigger_type == 'user_cancellation'`` and
    ``parent_call_id is None`` must surface as a ``type='event'`` row whose
    metadata carries the trigger_type so the SPA can render the cancel pill on
    cold reload.

    Regression guard for the full chain: cancel endpoint → durable system_event
    row → ``_build_timeline_from_parts`` → SPA timeline. Without this, the 2s
    timeout silently dropping the pill plus the SPA's refresh-replace wiping
    the in-memory synthesized notice would leave a cold reload with no visible
    cancel marker — the bug the system_event was added to fix.
    """
    parts = [
        _part("user", 0, content="Do the thing"),
        _part("agent_text", 1, content="Working on it.", call_id="a_running"),
        _part(
            "system_event",
            2,
            content=(
                "<system_events><user_cancellation>"
                "User cancelled the in-flight execution at 2026-05-14T12:00:00. "
                "Cancelled call IDs: a_running."
                "</user_cancellation></system_events>"
            ),
            extra_metadata={
                "trigger_type": "user_cancellation",
                "trigger_display": "User cancelled execution",
                "cancelled_call_ids": ["a_running"],
                "scope": "call",
                "triggered_by_user_id": "auth0|abc123",
                "root_call_id": "a_running",
                "run_id": None,
            },
        ),
    ]

    messages = _build_timeline_from_parts(parts=parts, metrics=[_metric("a_running")], attachments=None)

    event_rows = [m for m in messages if m.get("type") == "event"]
    assert len(event_rows) == 1, f"Expected exactly one event row, got: {messages}"
    event = event_rows[0]
    assert event.get("role") == "event"
    assert event.get("content") == "User cancelled execution"
    assert event.get("metadata", {}).get("trigger_type") == "user_cancellation"
    # The event sorts into the timeline by its own seq so the SPA renders it
    # alongside (not nested inside) the cancelled assistant turn.
    assert event.get("seq") == 2


def test_timeline_uses_system_event_trigger_type_default():
    parts = [
        _part(
            "system_event",
            0,
            content="<system_events>Artifact viewed</system_events>",
            extra_metadata={"trigger_display": "Artifact viewed"},
        ),
    ]

    messages = _build_timeline_from_parts(parts=parts, metrics=[], attachments=None)

    assert len(messages) == 1
    event_message = messages[0]
    assert event_message.get("type") == "event"
    assert event_message.get("metadata", {}).get("trigger_type") == "system_event"


def test_timeline_treats_naive_datetimes_as_utc():
    original_tz = os.environ.get("TZ")
    try:
        os.environ["TZ"] = "America/New_York"
        if hasattr(time, "tzset"):
            time.tzset()

        naive_utc_timestamp = datetime(2026, 2, 26, 1, 48, 51, 603264)
        expected_ms = int(naive_utc_timestamp.replace(tzinfo=timezone.utc).timestamp() * 1000)
        parts = [
            _part(
                "user",
                0,
                content="hello",
                started_at=naive_utc_timestamp,
            ),
        ]

        messages = _build_timeline_from_parts(parts=parts, metrics=[], attachments=None)
        assert messages[0]["timestamp"] == expected_ms
    finally:
        if original_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = original_tz
        if hasattr(time, "tzset"):
            time.tzset()


def test_timeline_rehydrates_root_and_nested_reasoning_separately():
    parts = [
        _part("user", 0, content="Pull the first Salesforce account"),
        _part(
            "agent_reasoning",
            1,
            content="**Handling missing Salesforce connection**",
            call_id="a_reason",
            extra_metadata={
                "show_in_timeline": False,
            },
        ),
        _part(
            "sub_agent_request",
            2,
            call_id="salesforce_sub",
            parent_call_id="a_reason",
            root_call_id="a_reason",
            tool_name="Salesforce",
            status="completed",
            input_data={"message": "Run the SOQL query"},
        ),
        _part(
            "sub_agent_response",
            3,
            part_id="salesforce_sub__response",
            call_id="salesforce_sub",
            parent_call_id="a_reason",
            root_call_id="a_reason",
            tool_name="Salesforce",
            status="completed",
            completed_at=utc_now_aware(),
        ),
        _part(
            "agent_reasoning",
            4,
            content="**Preparing task creation and SOQL query**",
            call_id="salesforce_sub",
            parent_call_id="salesforce_sub",
            root_call_id="a_reason",
            extra_metadata={
                "show_in_timeline": True,
            },
        ),
        _part(
            "agent_text",
            5,
            content="I can't execute the query right now because Salesforce isn't connected.",
            call_id="salesforce_sub",
            parent_call_id="salesforce_sub",
            root_call_id="a_reason",
        ),
        _part(
            "agent_text",
            6,
            content="Here's the exact SOQL I'll run once Salesforce is connected.",
            call_id="a_reason",
        ),
    ]

    messages = _build_timeline_from_parts(parts=parts, metrics=[_metric("a_reason")], attachments=None)
    assistant_messages = [m for m in messages if m.get("role") == "assistant"]
    assert len(assistant_messages) == 1

    assistant = assistant_messages[0]
    assert assistant.get("reasoningSummary") == "**Handling missing Salesforce connection**"
    assert assistant.get("content") == "Here's the exact SOQL I'll run once Salesforce is connected."

    events = assistant.get("unifiedEvents") or []
    # Root-level reasoning parts are now included in unifiedEvents as delta events.
    assert any(
        e.get("call_id") == "a_reason" and (e.get("metadata") or {}).get("content_type") == "reasoning" for e in events
    )

    nested_reasoning = next(
        e
        for e in events
        if e.get("call_id") == "salesforce_sub" and (e.get("metadata") or {}).get("content_type") == "reasoning"
    )
    nested_result = next(
        e
        for e in events
        if e.get("call_id") == "salesforce_sub"
        and e.get("content") == "I can't execute the query right now because Salesforce isn't connected."
    )

    assert nested_reasoning["content"] == "**Preparing task creation and SOQL query**"
    assert nested_reasoning["seq"] < nested_result["seq"]
