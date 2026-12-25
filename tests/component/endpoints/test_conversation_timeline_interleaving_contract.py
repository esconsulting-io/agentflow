from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agentflow_core.agent_chat_error_classifier import classify_agent_chat_error
from agentflow_core.agents.tool_dispatch import _normalize_terminal_tool_dispatch_outcome
from agentflow_core.app.endpoints.conversation_views import _build_timeline_from_parts
from agentflow_core.database.base import (
    AGENT_REASONING_PART_TYPE,
    AGENT_TEXT_PART_TYPE,
    ConversationPartData,
    ConversationRunData,
)
from agentflow_core.exceptions import ToolExecutionError
from agentflow_core.execution_contract import CACHED_TOOL_RESULT_KEY
from agentflow_core.models.executable import Event, EventType
from agentflow_core.stored_tool_results import tool_result_storage_metadata, tool_result_to_storage
from agentflow_core.streaming.event_json import event_to_public_dict


def _part(
    *,
    part_type: str,
    seq: int,
    part_id: str,
    started_at: datetime,
    content: str | None = None,
    call_id: str | None = None,
    parent_call_id: str | None = None,
    root_call_id: str | None = None,
    tool_name: str | None = None,
    status: str | None = None,
    input_data: dict | None = None,
    output_data: dict | None = None,
    error_info: dict | None = None,
    completed_at: datetime | None = None,
    display_metadata: dict | None = None,
    extra_metadata: dict | None = None,
) -> ConversationPartData:
    return ConversationPartData(
        id=part_id,
        conversation_id="conv_interleave_contract",
        part_type=part_type,
        seq=seq,
        content=content,
        call_id=call_id,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
        tool_name=tool_name,
        status=status,
        input_data=input_data,
        output_data=output_data,
        error_info=error_info,
        display_metadata=display_metadata or {},
        started_at=started_at,
        completed_at=completed_at,
        extra_metadata=extra_metadata or {},
    )


def _metric(call_id: str):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return SimpleNamespace(
        id=f"m_{call_id}",
        call_id=call_id,
        conversation_id="conv_interleave_contract",
        total_cost=0.05,
        duration_ms=900,
        timestamp=now,
        custom_metrics={
            "primary_model": "openai/gpt-5.4",
            "primary_total_tokens": 99,
            "primary_context_window_size": 128000,
            "primary_context_usage_percentage": 0.42,
        },
    )


@pytest.mark.parametrize(
    ("label", "expected_label"),
    [
        (None, "Mcp Mt Studio List Classes"),
        ("   ", "Mcp Mt Studio List Classes"),
        ("mcp_mt_studio_list_classes", "Mcp Mt Studio List Classes"),
        ("List Classes", "List Classes"),
        ("Studio API_v2", "Studio API_v2"),
    ],
)
@pytest.mark.parametrize("status", ["completed", "failed"])
def test_timeline_rehydrates_interleaved_text_tool_text_order_from_parts(
    label: str | None, expected_label: str, status: str
):
    base_ts = datetime.now(timezone.utc).replace(tzinfo=None)
    root_call_id = "agent_root_1"

    parts = [
        _part(
            part_type="user",
            seq=0,
            part_id="u1",
            content="open the guide",
            started_at=base_ts,
        ),
        _part(
            part_type=AGENT_TEXT_PART_TYPE,
            seq=10,
            part_id="a1_pre",
            content="I can pull any section you want.",
            call_id=root_call_id,
            started_at=base_ts + timedelta(milliseconds=10),
        ),
        _part(
            part_type="tool_request",
            seq=20,
            part_id="t1",
            call_id="tool_1",
            parent_call_id=root_call_id,
            root_call_id=root_call_id,
            tool_name="mcp_mt_studio_list_classes",
            display_metadata={"display_name": label} if label is not None else {},
            status=status,
            input_data={"query": "fabrikam fitness"},
            started_at=base_ts + timedelta(milliseconds=20),
        ),
        _part(
            part_type="tool_response",
            seq=21,
            part_id="t1__response",
            call_id="tool_1",
            parent_call_id=root_call_id,
            root_call_id=root_call_id,
            tool_name="mcp_mt_studio_list_classes",
            status=status,
            output_data={"result": {"hits": 3}},
            error_info={"error_message": "MCP user credential is not configured"} if status == "failed" else None,
            started_at=base_ts + timedelta(milliseconds=21),
            completed_at=base_ts + timedelta(milliseconds=21),
        ),
        _part(
            part_type=AGENT_TEXT_PART_TYPE,
            seq=30,
            part_id="a1_post",
            content="Here is what is in the guide at a high level.",
            call_id=root_call_id,
            started_at=base_ts + timedelta(milliseconds=30),
        ),
    ]

    messages = _build_timeline_from_parts(
        parts=parts,
        metrics=[_metric(root_call_id)],
        attachments=[],
        conversation_metadata={},
    )

    assistant_messages = [m for m in messages if m["role"] == "assistant"]
    assert len(assistant_messages) == 1

    events = assistant_messages[0]["unifiedEvents"]
    assert isinstance(events, list) and events

    pre_delta = next(
        e for e in events if e.get("type") == "delta" and e.get("content") == "I can pull any section you want."
    )
    tool_start = next(
        e for e in events if e.get("type") == "start" and e.get("call_type") == "tool" and e.get("call_id") == "tool_1"
    )
    tool_end = next(
        e
        for e in events
        if e.get("type") == ("error" if status == "failed" else "end")
        and e.get("call_type") == "tool"
        and e.get("call_id") == "tool_1"
    )
    post_delta = next(
        e
        for e in events
        if e.get("type") == "delta" and e.get("content") == "Here is what is in the guide at a high level."
    )

    assert pre_delta["seq"] < tool_start["seq"] < tool_end["seq"] < post_delta["seq"]
    assert tool_start["display_config"]["title"] == expected_label
    assert tool_start["metadata"]["display_name"] == expected_label
    assert tool_end["display_config"]["title"] == expected_label
    assert tool_end["metadata"]["display_name"] == expected_label
    assert tool_start["call_name"] == "mcp_mt_studio_list_classes"
    assert parts[2].display_metadata == ({"display_name": label} if label is not None else {})


@pytest.mark.parametrize("code", ["MCP_AUTH_REQUIRED", "MCP_REAUTH_REQUIRED"])
def test_timeline_preserves_executable_auth_details_through_dispatch_persistence(code):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    details = {
        "auth_type": "oauth",
        "credential_scope": "user",
        "server_id": "server-id",
        "server_name": "linear",
        "reason": "missing_credential" if code == "MCP_AUTH_REQUIRED" else "reauth_required",
        "resume_safe": code == "MCP_AUTH_REQUIRED",
    }
    failure = ToolExecutionError(
        message="Connect Linear to continue",
        tool_name="connect_linear",
        error_type=code,
        is_retryable=False,
        inputs={"api_key": "fixture-secret"},
        details=details,
    )
    assert classify_agent_chat_error(exc=failure) == {
        "error_source": "tool",
        "error_category": "tool_auth",
        "retryable": False,
    }
    # Cross the real exception serialization boundary without retaining the exception
    # instance or classification: reload must recover the same actionable tool error.
    serialized = failure.to_error_info().model_dump(mode="json", exclude_none=True)
    result = {
        "error_type": serialized["error_type"],
        "error_message": serialized["error_message"],
        "retryable": serialized["retryable"],
        "request_id": "root",
        "error_info": {key: serialized[key] for key in ("tool_name", "inputs", "details")},
        "executable": {"name": "connect_linear"},
        "private_provider_debug": "do not project arbitrary output",
    }
    outcome = _normalize_terminal_tool_dispatch_outcome(
        tool_name="connect_linear",
        result=result,
        is_sub_agent=False,
        terminal_event_seen=True,
        terminal_end_seen=False,
        terminal_error_seen=True,
        terminal_outcome=None,
        terminal_part_seq=21,
    )
    parts = [
        _part(part_type="user", seq=0, part_id="user", started_at=now, content="Get workspace"),
        _part(
            part_type=AGENT_TEXT_PART_TYPE,
            seq=10,
            part_id="answer",
            started_at=now,
            call_id="root",
            root_call_id="root",
            content="Connect your account first.",
        ),
        _part(
            part_type="tool_request",
            seq=20,
            part_id="request",
            started_at=now,
            call_id="blocked",
            parent_call_id="root",
            root_call_id="root",
            tool_name="connect_linear",
            input_data={},
            status="completed",
        ),
        _part(
            part_type="tool_response",
            seq=21,
            part_id="response",
            started_at=now,
            completed_at=now,
            call_id="blocked",
            parent_call_id="root",
            root_call_id="root",
            tool_name="connect_linear",
            status=outcome.persistence_status,
            output_data=outcome.persistence_output_data,
            error_info=outcome.persistence_error_info,
        ),
    ]
    messages = _build_timeline_from_parts(parts=parts, metrics=[], attachments=[], conversation_metadata={})
    events = next(message for message in messages if message["role"] == "assistant")["unifiedEvents"]
    error = next(event for event in events if event["type"] == "error")
    assert error["call_id"] == "blocked"
    assert error["parent_call_id"] == error["root_call_id"] == "root"
    expected = {
        "code": "tool_auth",
        "message": "Connect Linear to continue",
        "error_type": code,
        "error_message": "Connect Linear to continue",
        "error_source": "tool",
        "error_category": "tool_auth",
        "retryable": False,
        "request_id": "root",
        "error_info": {"tool_name": "connect_linear", "details": details},
    }
    assert error["content"] == expected
    live = event_to_public_dict(Event(EventType.ERROR, "blocked", "root", "root", result))
    assert live["content"] == expected
    assert result["error_info"]["inputs"] == {"api_key": "[REDACTED]"}
    assert failure.inputs == {"api_key": "fixture-secret"}


def test_timeline_uses_visible_assistant_part_for_message_identity_when_reasoning_arrives_last():
    base_ts = datetime.now(timezone.utc).replace(tzinfo=None)
    root_call_id = "agent_root_reasoning_last"

    parts = [
        _part(
            part_type="user",
            seq=0,
            part_id="u1",
            content="show the gallery",
            started_at=base_ts,
        ),
        _part(
            part_type=AGENT_TEXT_PART_TYPE,
            seq=10,
            part_id="a_visible",
            content="Here is the gallery.",
            call_id=root_call_id,
            started_at=base_ts + timedelta(milliseconds=10),
            completed_at=base_ts + timedelta(milliseconds=100),
        ),
        _part(
            part_type=AGENT_REASONING_PART_TYPE,
            seq=20,
            part_id="a_reasoning",
            content="I found two usable images.",
            call_id=root_call_id,
            started_at=base_ts + timedelta(milliseconds=200),
            completed_at=base_ts + timedelta(milliseconds=200),
            extra_metadata={"show_in_timeline": False},
        ),
    ]

    messages = _build_timeline_from_parts(
        parts=parts,
        metrics=[_metric(root_call_id)],
        attachments=[],
        conversation_metadata={},
    )

    assistant_message = next(m for m in messages if m["role"] == "assistant")
    assert assistant_message["id"] == "a_visible"
    assert assistant_message["request_user_part_id"] == "u1"
    assert assistant_message["feedback_part_id"] == "a_visible"
    assert assistant_message["feedback_enabled"] is True
    assert assistant_message["seq"] == 10
    assert assistant_message["content"] == "Here is the gallery."
    assert assistant_message["reasoningSummary"] == "I found two usable images."


def test_timeline_hides_reasoning_for_system_generated_turns():
    base_ts = datetime.now(timezone.utc).replace(tzinfo=None)
    root_call_id = "agent_root_goal_follow_up"
    parts = [
        _part(
            part_type="user",
            seq=0,
            part_id="u_goal_follow_up",
            content="Continue the goal.",
            started_at=base_ts,
            extra_metadata={
                "ui_hidden": True,
                "trigger_type": "goal_started",
                "trigger_display": "Goal started",
            },
        ),
        _part(
            part_type=AGENT_REASONING_PART_TYPE,
            seq=10,
            part_id="a_reasoning",
            content="I should inspect the goal contract before choosing a tool.",
            call_id=root_call_id,
            started_at=base_ts + timedelta(milliseconds=10),
            extra_metadata={"show_in_timeline": False},
        ),
        _part(
            part_type=AGENT_TEXT_PART_TYPE,
            seq=20,
            part_id="a_visible",
            content="I started working on the goal.",
            call_id=root_call_id,
            started_at=base_ts + timedelta(milliseconds=20),
        ),
    ]

    messages = _build_timeline_from_parts(
        parts=parts,
        metrics=[_metric(root_call_id)],
        attachments=[],
        conversation_metadata={},
    )

    assert any(message["role"] == "event" and message["content"] == "Goal started" for message in messages)
    assistant_message = next(message for message in messages if message["role"] == "assistant")
    assert assistant_message["content"] == "I started working on the goal."
    assert "reasoningSummary" not in assistant_message


@pytest.mark.parametrize("automated", [False, True])
def test_automated_turn_has_a_trigger_receipt_instead_of_impersonating_user_input(automated: bool):
    now = datetime(2026, 11, 27, 12)
    parts = [
        _part(part_type="user", seq=0, part_id="trigger", content="Run saved instructions.", started_at=now),
        _part(
            part_type=AGENT_TEXT_PART_TYPE,
            seq=1,
            part_id="answer",
            call_id="agent-run",
            content="Here is the result.",
            status="completed",
            started_at=now,
        ),
    ]
    run = ConversationRunData(
        id="run",
        conversation_id="conv_interleave_contract",
        message_id="trigger",
        root_call_id="agent-run",
        status="completed",
        started_at=now,
        updated_at=now,
        completed_at=now,
        metadata={
            "accepted_request": {
                "request": {"automated": automated, "origin_metadata": {"trigger_display": "Record watcher triggered"}}
            }
        },
    )
    messages = _build_timeline_from_parts(parts=parts, metrics=[], runs=[run])
    assert [(message["role"], message["content"]) for message in messages] == [
        ("event", "Record watcher triggered") if automated else ("user", "Run saved instructions."),
        ("assistant", "Here is the result."),
    ]
    if automated:
        assert messages[0]["metadata"] == {"ui_hidden": True, "trigger_type": "automation_run"}


@pytest.mark.parametrize(("visibility", "role"), [(None, "user"), ("ui_hidden", "event"), ("fully_hidden", None)])
def test_evaluation_input_evidence_respects_explicit_hidden_controls(visibility, role):
    now = datetime(2026, 11, 27, 12)
    user = _part(
        part_type="user",
        seq=0,
        part_id="judge-input",
        content="Recorded judge input",
        started_at=now,
        extra_metadata={visibility: True} if visibility else {},
    )
    run = ConversationRunData(
        id="judge-run",
        conversation_id=user.conversation_id,
        message_id=user.id,
        root_call_id="judge",
        status="completed",
        started_at=now,
        updated_at=now,
        metadata={"accepted_request": {"request": {"automated": True}}},
    )
    messages = _build_timeline_from_parts(
        parts=[user],
        metrics=[],
        runs=[run],
        conversation_origin_type="experiment",
        conversation_origin_metadata={"surface": "internal_eval"},
    )
    assert [(message["role"], message["content"]) for message in messages] == (
        [] if role is None else [(role, "Recorded judge input" if role == "user" else "Automation triggered")]
    )


def test_timeline_emits_live_tool_output_for_pending_panel_tool():
    base_ts = datetime.now(timezone.utc).replace(tzinfo=None)
    root_call_id = "agent_root_live_call"

    parts = [
        _part(
            part_type="user",
            seq=0,
            part_id="u1",
            content="run the export",
            started_at=base_ts,
        ),
        _part(
            part_type=AGENT_TEXT_PART_TYPE,
            seq=10,
            part_id="a1",
            content="Starting the export.",
            call_id=root_call_id,
            started_at=base_ts + timedelta(milliseconds=10),
        ),
        _part(
            part_type="tool_request",
            seq=20,
            part_id="tool_call_live",
            call_id="tool_call_live",
            parent_call_id=root_call_id,
            root_call_id=root_call_id,
            tool_name="long_running_operation",
            status="running",
            input_data={"operation": "export"},
            output_data={
                "type": "tool_result_delta",
                "result_type": "operation_transcript",
                "operation_id": "operation_123",
                "status": "in-progress",
                "transcript_messages": [{"role": "assistant", "content": "Hi Alex"}],
            },
            display_metadata={"label": "Long Operation", "show_in_panel": True},
            started_at=base_ts + timedelta(milliseconds=20),
        ),
    ]

    messages = _build_timeline_from_parts(
        parts=parts,
        metrics=[_metric(root_call_id)],
        attachments=[],
        conversation_metadata={},
    )

    assistant = next(m for m in messages if m["role"] == "assistant")
    live_delta = next(
        event
        for event in assistant["unifiedEvents"]
        if event["type"] == "delta" and event["call_id"] == "tool_call_live"
    )

    assert live_delta["content"]["operation_id"] == "operation_123"
    assert live_delta["content"]["transcript_messages"][0]["content"] == "Hi Alex"
    assert live_delta["metadata"]["content_type"] == "tool_result_delta"
    assert live_delta["metadata"]["live_output"] is True
    assert live_delta["metadata"]["show_in_panel"] is True


@pytest.mark.parametrize(
    ("natural_result", "cached_summary", "status"),
    [
        ({"result": "answer", "other": {"kept": True}}, None, "completed"),
        ({"result": "business", "type": "string"}, None, "completed"),
        (
            {"full_answer": "complete stored answer"},
            {"result": "domain value", "preview": "current answer", "answer_preview": "historical answer"},
            "completed",
        ),
        (False, None, "cancelled"),
        (None, None, "cancelled"),
    ],
)
def test_timeline_ignores_stale_live_tool_output_after_terminal_response(natural_result, cached_summary, status):
    base_ts = datetime.now(timezone.utc).replace(tzinfo=None)
    root_call_id = "agent_root_completed_live_call"

    stored_result = tool_result_to_storage(natural_result)
    storage_metadata = tool_result_storage_metadata(natural_result)
    if status == "cancelled":
        storage_metadata["terminal_outcome"] = "user_stopped"
    if cached_summary is not None:
        storage_metadata[CACHED_TOOL_RESULT_KEY] = {"summary": cached_summary, "cache_id": "cr_saved"}

    parts = [
        _part(
            part_type="user",
            seq=0,
            part_id="u1",
            content="run the export",
            started_at=base_ts,
        ),
        _part(
            part_type=AGENT_TEXT_PART_TYPE,
            seq=10,
            part_id="a1",
            content="The export is done.",
            call_id=root_call_id,
            started_at=base_ts + timedelta(milliseconds=10),
        ),
        _part(
            part_type="tool_request",
            seq=20,
            part_id="tool_call_completed",
            call_id="tool_call_completed",
            parent_call_id=root_call_id,
            root_call_id=root_call_id,
            tool_name="long_running_operation",
            status="completed",
            input_data={"operation": "export"},
            output_data={
                "type": "tool_result_delta",
                "result_type": "operation_transcript",
                "operation_id": "operation_123",
                "status": "in-progress",
                "transcript_messages": [{"role": "assistant", "content": "Hi Alex"}],
            },
            display_metadata={"label": "Long Operation", "show_in_panel": True},
            started_at=base_ts + timedelta(milliseconds=20),
        ),
        _part(
            part_type="tool_response",
            seq=21,
            part_id="tool_call_completed__response",
            call_id="tool_call_completed",
            parent_call_id=root_call_id,
            root_call_id=root_call_id,
            tool_name="long_running_operation",
            status=status,
            output_data=stored_result,
            extra_metadata=storage_metadata,
            started_at=base_ts + timedelta(milliseconds=21),
            completed_at=base_ts + timedelta(milliseconds=21),
        ),
    ]

    messages = _build_timeline_from_parts(
        parts=parts,
        metrics=[_metric(root_call_id)],
        attachments=[],
        conversation_metadata={},
    )

    assistant = next(m for m in messages if m["role"] == "assistant")
    tool_events = [event for event in assistant["unifiedEvents"] if event.get("call_id") == "tool_call_completed"]

    assert [event["type"] for event in tool_events] == ["start", "end"]
    end_event = tool_events[-1]
    public_result = {**cached_summary, "cache_id": "cr_saved"} if cached_summary is not None else natural_result
    if status == "cancelled" and public_result is None:
        public_result = {"cancelled": True, "status": "cancelled", "terminal_outcome": "user_stopped"}
    live = event_to_public_dict(Event.end(call_id="tool_call_completed", result=public_result))
    assert end_event["content"] == live["content"] == {"result": public_result}
    # The consumer may unwrap only the canonical outer result, never a
    # domain-owned result/type/preview key inside the natural value.
    assert parts[-1].output_data == stored_result
    assert end_event["metadata"]["execution_status"] == status
    if status == "cancelled":
        assert end_event["metadata"]["terminal_outcome"] == "user_stopped"
    assert all(event.get("metadata", {}).get("live_output") is not True for event in tool_events)


@pytest.mark.parametrize("versioned", [True, False])
def test_completed_artifact_edit_retains_saved_snapshot_for_stream_resume(versioned):
    base_ts = datetime(2026, 10, 16, 1, 49, 56)
    root = "agent_artifact_revision"
    saved = {
        "type": "artifact_result_delta",
        "artifact_id": "art_revision",
        "artifact_type": "custom_artifact_map",
        "conversation_id": "conv_interleave_contract",
        "content": {"places": [{"lat": 35.6762, "lng": 139.6503, "label": "東京 — updated"}]},
        "state": {"stream_status": "complete"},
        "updated_at": "2026-10-16T01:49:56Z",
    }
    if not versioned:
        del saved["updated_at"]
    parts = [
        _part(part_type="user", seq=0, part_id="u1", content="Update the label", started_at=base_ts),
        _part(
            part_type=AGENT_TEXT_PART_TYPE, seq=10, part_id="a1", content="Updated.", call_id=root, started_at=base_ts
        ),
        _part(
            part_type="tool_request",
            seq=20,
            part_id="revision",
            call_id="revision",
            parent_call_id=root,
            root_call_id=root,
            tool_name="update_artifact",
            status="completed",
            output_data=saved,
            started_at=base_ts,
        ),
        _part(
            part_type="tool_response",
            seq=21,
            part_id="revision_response",
            call_id="revision",
            parent_call_id=root,
            root_call_id=root,
            tool_name="update_artifact",
            status="completed",
            output_data={"saved": True, "artifact_ids": ["art_revision"]},
            started_at=base_ts,
            completed_at=base_ts,
        ),
    ]
    messages = _build_timeline_from_parts(
        parts=parts, metrics=[_metric(root)], attachments=[], conversation_metadata={}
    )
    assistant = next(message for message in messages if message["role"] == "assistant")
    events = [event for event in assistant["unifiedEvents"] if event.get("call_id") == "revision"]
    assert [event["type"] for event in events] == (["start", "delta", "end"] if versioned else ["start", "end"])
    if versioned:
        assert events[1]["content"] == saved
        assert events[1]["metadata"]["content_type"] == "artifact_result_delta"
    assert events[-1]["content"] == {"result": {"saved": True, "artifact_ids": ["art_revision"]}}


def test_timeline_marks_reasoning_only_assistant_message_as_not_feedbackable():
    base_ts = datetime.now(timezone.utc).replace(tzinfo=None)
    root_call_id = "agent_root_reasoning_only"

    parts = [
        _part(
            part_type="user",
            seq=0,
            part_id="u1",
            content="think this through",
            started_at=base_ts,
        ),
        _part(
            part_type=AGENT_REASONING_PART_TYPE,
            seq=10,
            part_id="a_reasoning_only",
            content="I considered the available evidence.",
            call_id=root_call_id,
            started_at=base_ts + timedelta(milliseconds=10),
            completed_at=base_ts + timedelta(milliseconds=10),
            extra_metadata={"show_in_timeline": False},
        ),
        _part(
            part_type=AGENT_REASONING_PART_TYPE,
            seq=30,
            part_id="a_reasoning_only_later",
            content="I did one final pass.",
            call_id=root_call_id,
            started_at=base_ts + timedelta(milliseconds=30),
            completed_at=base_ts + timedelta(milliseconds=30),
            extra_metadata={"show_in_timeline": False},
        ),
    ]

    messages = _build_timeline_from_parts(
        parts=parts,
        metrics=[_metric(root_call_id)],
        attachments=[],
        conversation_metadata={},
    )

    assistant_message = next(m for m in messages if m["role"] == "assistant")
    assert assistant_message["id"] == f"assistant_{root_call_id}"
    assert assistant_message["feedback_part_id"] is None
    assert assistant_message["feedback_enabled"] is False
    assert assistant_message["feedback"] is None
    assert assistant_message["feedback_updated_at"] is None
    assert assistant_message["seq"] == 10
    assert assistant_message["reasoningSummary"] == "I considered the available evidence.\n\nI did one final pass."


def test_timeline_reasoning_only_message_seq_falls_back_to_zero_when_part_seq_missing():
    base_ts = datetime.now(timezone.utc).replace(tzinfo=None)
    root_call_id = "agent_root_reasoning_only_no_seq"

    parts = [
        _part(
            part_type="user",
            seq=0,
            part_id="u1",
            content="think this through",
            started_at=base_ts,
        ),
        _part(
            part_type=AGENT_REASONING_PART_TYPE,
            seq=10,
            part_id="a_reasoning_only",
            content="I considered the available evidence.",
            call_id=root_call_id,
            started_at=base_ts + timedelta(milliseconds=10),
            completed_at=base_ts + timedelta(milliseconds=10),
            extra_metadata={"show_in_timeline": False},
        ),
    ]
    parts[1].seq = None  # type: ignore[assignment]

    messages = _build_timeline_from_parts(
        parts=parts,
        metrics=[_metric(root_call_id)],
        attachments=[],
        conversation_metadata={},
    )

    assistant_message = next(m for m in messages if m["role"] == "assistant")
    assert assistant_message["seq"] == 0
