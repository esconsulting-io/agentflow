"""Shared SSE event shapes for live chat and durable conversation recovery."""

from __future__ import annotations

from typing import Any, Literal

from framework.utils.datetime_utils import utc_now_aware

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
) -> dict[str, Any]:
    return {
        "type": "stream_detached",
        "call_id": root_call_id,
        "root_call_id": root_call_id,
        "content": {
            "terminal": True,
            "reason": reason,
            "conversation_id": conversation_id,
            "recovery_stream": conversation_recovery_stream_url(conversation_id),
            "message": "Live event delivery detached because the subscriber fell behind.",
        },
        "timestamp": timestamp or utc_event_timestamp(),
    }


def stream_accepted_event(
    *,
    conversation_id: str,
    message_id: str,
    root_call_id: str,
    conversation_run_id: str | None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    content: dict[str, Any] = {
        "conversation_id": conversation_id,
        "message_id": message_id,
        "recovery_stream": conversation_recovery_stream_url(conversation_id),
    }
    if conversation_run_id is not None:
        content["conversation_run_id"] = conversation_run_id
    return {
        "type": "stream_accepted",
        "call_id": root_call_id,
        "root_call_id": root_call_id,
        "content": content,
        "timestamp": timestamp or utc_event_timestamp(),
    }


def stream_run_started_event(
    *,
    conversation_id: str,
    root_call_id: str,
    conversation_run_id: str,
    timestamp: str | None = None,
) -> dict[str, Any]:
    return {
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


def conversation_stream_event(
    *,
    event_type: Literal["conversation_snapshot", "conversation_update"],
    conversation_id: str,
    event_id: str,
    seq: int,
    content: dict[str, Any],
    timestamp: str | None = None,
) -> dict[str, Any]:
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
    cursor: dict[str, Any],
    seq: int,
    timestamp: str | None = None,
) -> dict[str, Any]:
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
