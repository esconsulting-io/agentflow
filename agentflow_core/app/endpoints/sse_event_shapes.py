"""Shared SSE event shapes for live chat and durable conversation recovery."""

from __future__ import annotations

from typing import Any, Literal

from agentflow_core.live_content import TOOL_PROGRESS_CONTENT_TYPE
from agentflow_core.streaming.run_contract import AcceptedFrame, DetachedFrame, RunStartedFrame
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.json_types import JsonObject

CONVERSATION_STREAM_RECOVERY_MODE = "snapshot"


def utc_event_timestamp() -> str:
    return utc_now_aware().isoformat()


def conversation_recovery_stream_url(conversation_id: str | None) -> str | None:
    return f"/api/v1/conversations/{conversation_id}/stream" if conversation_id else None


def stream_detached_event(
    *,
    root_call_id: str | None,
    conversation_id: str | None,
    reason: str,
    timestamp: str | None = None,
) -> JsonObject:
    return DetachedFrame.model_validate(
        {
            "type": "stream_detached",
            "call_id": root_call_id,
            "root_call_id": root_call_id,
            "content": {
                "terminal": True,
                "reason": reason,
                "conversation_id": conversation_id,
                "recovery_stream": conversation_recovery_stream_url(conversation_id),
                "message": (
                    "Live event delivery detached because the subscriber fell behind."
                    if reason == "subscriber_overrun"
                    else "Live events are unavailable. Reconnect to the conversation."
                ),
            },
            "timestamp": timestamp or utc_event_timestamp(),
        }
    ).model_dump(exclude_unset=True)


def stream_accepted_event(
    *,
    conversation_id: str,
    message_id: str,
    root_call_id: str,
    conversation_run_id: str | None,
    timestamp: str | None = None,
) -> JsonObject:
    content: dict[str, Any] = {
        "conversation_id": conversation_id,
        "message_id": message_id,
        "recovery_stream": conversation_recovery_stream_url(conversation_id),
    }
    if conversation_run_id is not None:
        content["conversation_run_id"] = conversation_run_id
    return AcceptedFrame.model_validate(
        {
            "type": "stream_accepted",
            "call_id": root_call_id,
            "root_call_id": root_call_id,
            "content": content,
            "timestamp": timestamp or utc_event_timestamp(),
        }
    ).model_dump(exclude_unset=True)


def stream_run_started_event(
    *,
    conversation_id: str,
    root_call_id: str,
    conversation_run_id: str,
    timestamp: str | None = None,
) -> JsonObject:
    return RunStartedFrame.model_validate(
        {
            "type": "stream_run_started",
            "call_id": root_call_id,
            "root_call_id": root_call_id,
            "content": {
                "conversation_id": conversation_id,
                "conversation_run_id": conversation_run_id,
                "recovery_stream": conversation_recovery_stream_url(conversation_id),
            },
            "timestamp": timestamp or utc_event_timestamp(),
        }
    ).model_dump(exclude_unset=True)


def stream_progress_event(
    *,
    root_call_id: str,
    phase: str,
    status: str,
    conversation_id: str | None = None,
    parent_call_id: str | None = None,
    timestamp: str | None = None,
) -> JsonObject:
    """Transient live-status delta for stream setup and model prefill."""
    metadata = {
        "content_type": TOOL_PROGRESS_CONTENT_TYPE,
        "live_output": True,
        "show_in_timeline": False,
        "show_in_panel": False,
        "display_name": "Agent",
    }
    content: dict[str, Any] = {
        "type": TOOL_PROGRESS_CONTENT_TYPE,
        "phase": phase,
        "status": status,
    }
    if conversation_id is not None:
        content["conversation_id"] = conversation_id
    return {
        "type": "delta",
        "call_id": root_call_id,
        "root_call_id": root_call_id,
        "parent_call_id": parent_call_id,
        "content": content,
        "metadata": metadata,
        "timestamp": timestamp or utc_event_timestamp(),
    }


def conversation_stream_event(
    *,
    event_type: Literal["conversation_snapshot", "conversation_update"],
    conversation_id: str,
    event_id: str,
    seq: int,
    content: JsonObject,
    timestamp: str | None = None,
) -> JsonObject:
    return {
        "event_id": event_id,
        "type": event_type,
        "conversation_id": conversation_id,
        "timestamp": timestamp or utc_event_timestamp(),
        "seq": seq,
        "content": content,
    }


def conversation_stream_complete_event(
    *,
    conversation_id: str,
    event_id: str,
    cursor: JsonObject,
    seq: int,
    timestamp: str | None = None,
) -> JsonObject:
    return {
        "event_id": event_id,
        "type": "conversation_stream_complete",
        "conversation_id": conversation_id,
        "content": {
            "conversation_id": conversation_id,
            "cursor": cursor,
        },
        "timestamp": timestamp or utc_event_timestamp(),
        "seq": seq,
    }
