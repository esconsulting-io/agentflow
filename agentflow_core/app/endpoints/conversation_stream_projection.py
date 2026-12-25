"""Project conversation stream snapshots into signatures, part payloads, deltas and SSE events.

The conversation stream endpoint (``app.endpoints.conversations``) reads a conversation's
parts, runs and markers and builds a snapshot dict. This module owns everything that is
derived from those rows or snapshots without further I/O:

- the compact part payload the stream compares between snapshots;
- the change signatures that decide whether anything visible changed;
- the cursor, its SSE event id and the resume-cursor parser;
- the delta between two snapshots and the snapshot/update events sent to clients.

Every function here is pure, so a stream test can count or check each step directly.
"""

import hashlib
import json
from typing import Any, Literal

from agentflow_core.app.endpoints.sse_event_shapes import conversation_stream_event
from agentflow_core.database.base import (
    AGENT_TEXT_PART_TYPE,
    CONVERSATION_STREAMING_TEXT_SIGNATURE_FIELD_SEPARATOR,
    CONVERSATION_STREAMING_TEXT_SIGNATURE_ROW_SEPARATOR,
    ConversationPartData,
)
from agentflow_core.database.conversation_title_store import TITLE_STATE_KEY, TitleState
from agentflow_core.execution_contract import PENDING_EXECUTION_STATUSES, is_execution_request_part_type
from agentflow_core.utils.datetime_utils import iso_or_none
from agentflow_core.utils.json_types import JsonObject

_RUN_SIGNATURE_VOLATILE_FIELDS = frozenset({"updated_at"})
_CHANGE_STATE_CURSOR_KEYS = frozenset(
    {
        "max_seq",
        "part_count",
        "parts_latest_time",
        "run_count",
        "marker_count",
        "conversation_updated_at",
        "run_statuses",
        "run_signatures",
        "active_run_ids",
        "streaming_text_count",
        "streaming_text_signature",
        "pending_execution_count",
        "pending_execution_signature",
        "pending_collaboration",
        "marker_signatures",
        "budget_warning_signatures",
        "conversation_replay_version",
    }
)


def is_streaming_text_part(part: ConversationPartData) -> bool:
    # Only assistant transcript rows should keep the stream open while
    # checkpointed text is still landing.
    if part.part_type != AGENT_TEXT_PART_TYPE:
        return False
    extra = part.extra_metadata
    return part.status == "streaming" or extra.get("stream_state") == "streaming"


def is_pending_execution_part(part: ConversationPartData) -> bool:
    return is_execution_request_part_type(part.part_type) and part.status in PENDING_EXECUTION_STATUSES


def snapshot_signature(snapshot: JsonObject) -> str:
    """Stable signature for change detection between persisted snapshots.

    Excludes ``updated_at`` from each run payload so routine lifecycle
    freshness updates do not flip the signature when no user-visible state
    has changed. The full snapshot (with timestamps) still flows to clients
    via the SSE payload.
    """
    runs_signature = [
        {k: v for k, v in run.items() if k not in _RUN_SIGNATURE_VOLATILE_FIELDS} for run in snapshot.get("runs", [])
    ]
    signature_view = {**public_snapshot(snapshot), "runs": runs_signature}
    signature_view["_public_parts"] = [_public_part_delta(part) for part in snapshot.get("_parts", [])]
    return json.dumps(signature_view, default=str, separators=(",", ":"), sort_keys=True)


def run_change_signature(run_payload: JsonObject) -> JsonObject:
    """A run's response payload without the fields that change on routine lifecycle refreshes."""
    return {k: v for k, v in run_payload.items() if k not in _RUN_SIGNATURE_VOLATILE_FIELDS}


def change_signature(change_state: JsonObject) -> str:
    signature_state = {key: value for key, value in change_state.items() if not key.startswith("_")}
    return json.dumps(signature_state, default=str, separators=(",", ":"), sort_keys=True)


def streaming_text_signature(parts: list[Any]) -> str | None:
    signature_parts = []
    for part in sorted(parts, key=lambda item: (item.seq, item.id)):
        if not is_streaming_text_part(part):
            continue
        extra = part.extra_metadata
        content_digest = hashlib.md5((part.content or "").encode("utf-8"), usedforsecurity=False).hexdigest()
        signature_parts.append(
            CONVERSATION_STREAMING_TEXT_SIGNATURE_FIELD_SEPARATOR.join(
                [
                    part.id,
                    str(part.seq),
                    part.status or "",
                    str(extra.get("stream_state") or ""),
                    str(len((part.content or "").encode("utf-8"))),
                    content_digest,
                ]
            )
        )
    if not signature_parts:
        return None
    signature_payload = CONVERSATION_STREAMING_TEXT_SIGNATURE_ROW_SEPARATOR.join(signature_parts)
    return hashlib.md5(signature_payload.encode("utf-8"), usedforsecurity=False).hexdigest()


def change_state_from_snapshot(snapshot: JsonObject) -> JsonObject:
    cursor = snapshot.get("cursor", {})
    return {
        "is_active": bool(snapshot.get("is_active")),
        "cursor": {key: cursor.get(key) for key in _CHANGE_STATE_CURSOR_KEYS},
    }


def _cursor_fingerprint(cursor: dict[str, Any]) -> str:
    encoded = json.dumps(cursor, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:12]


def sse_id(
    conversation_id: str,
    cursor: JsonObject,
) -> str:
    max_seq = int(cursor.get("max_seq") or 0)
    replay_version = int(cursor.get("conversation_replay_version") or 0)
    state = _cursor_fingerprint(cursor)
    return f"conversation:{conversation_id}:seq:{max_seq}:replay:{replay_version}:state:{state}"


def part_payload(part: ConversationPartData) -> JsonObject:
    """Build the compact internal part view used for stream delta detection."""
    return {
        "id": part.id,
        "conversation_id": part.conversation_id,
        "part_type": part.part_type,
        "seq": part.seq,
        "content": part.content,
        "enrichment_data": part.enrichment_data,
        "call_id": part.call_id,
        "parent_call_id": part.parent_call_id,
        "root_call_id": part.root_call_id,
        "tool_name": part.tool_name,
        "error_info": part.error_info,
        "status": part.status,
        "started_at": iso_or_none(part.started_at),
        "completed_at": iso_or_none(part.completed_at),
        "duration_ms": part.duration_ms,
        "replaced_at": iso_or_none(part.replaced_at),
        "display_metadata": part.display_metadata,
        "extra_metadata": part.extra_metadata,
        "feedback": part.feedback,
        "feedback_updated_at": iso_or_none(part.feedback_updated_at),
    }


def cursor_seq(cursor: Any, *, conversation_id: str | None = None) -> int | None:
    # Use `str.isdecimal()` rather than `str.isdigit()`. `isdigit()` returns
    # True for Unicode superscripts like "²"/"³" that `int()` cannot parse,
    # so a malformed cursor would slip past the guard and raise
    # `ValueError` inside the lazily-evaluated SSE generator — by then the
    # `StreamingResponse` has already been returned, so the exception
    # escapes the endpoint's try/except and tears the stream down
    # mid-flight. `isdecimal()` only matches characters `int()` accepts.
    if not isinstance(cursor, str) or not cursor:
        return None
    if cursor != cursor.strip():
        return None
    parts = cursor.split(":")
    if (
        len(parts) not in (8, 9)
        or parts[0] != "conversation"
        or not parts[1]
        or parts[2] != "seq"
        or parts[4] != "replay"
        or not parts[5].isdecimal()
    ):
        return None
    if len(parts) >= 8 and (parts[6] != "state" or not parts[7]):
        return None
    if len(parts) == 9 and parts[8] != "complete":
        return None
    if conversation_id is not None and parts[1] != conversation_id:
        return None
    seq_candidate = parts[3]
    return int(seq_candidate) if seq_candidate.isdecimal() else None


def public_snapshot(snapshot: JsonObject) -> JsonObject:
    return {key: value for key, value in snapshot.items() if not key.startswith("_")}


def _public_part_delta(part: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": part["id"],
        "part_type": part["part_type"],
        "seq": part["seq"],
        "status": part["status"],
        "feedback": part["feedback"],
        "feedback_updated_at": part["feedback_updated_at"],
    }


def stream_delta(previous_snapshot: JsonObject, snapshot: JsonObject) -> JsonObject:
    if snapshot.get("_delta_base_id") == id(previous_snapshot):
        return snapshot["_delta"]
    previous_parts = {part["id"]: _public_part_delta(part) for part in previous_snapshot["_parts"]}
    current_parts = [_public_part_delta(part) for part in snapshot["_parts"]]
    changed_parts = [part for part in current_parts if previous_parts.get(part["id"]) != part]
    current_part_ids = {part["id"] for part in current_parts}

    previous_messages = {message["id"]: message for message in previous_snapshot["messages"]}
    current_messages = snapshot["messages"]
    changed_messages = [message for message in current_messages if previous_messages.get(message["id"]) != message]
    current_message_ids = {message["id"] for message in current_messages}

    return {
        "conversation": snapshot["conversation"],
        "messages": changed_messages,
        "removed_message_ids": sorted(set(previous_messages) - current_message_ids),
        "changed_parts": changed_parts,
        "removed_part_ids": sorted(set(previous_parts) - current_part_ids),
        "runs": snapshot["runs"],
        "markers": snapshot["markers"],
        "is_active": snapshot["is_active"],
        "active_run_ids": snapshot["active_run_ids"],
        "cursor": snapshot["cursor"],
    }


def snapshot_or_update_event(
    event_type: Literal["conversation_snapshot", "conversation_update"],
    conversation_id: str,
    snapshot: JsonObject,
    *,
    previous_snapshot: JsonObject | None = None,
) -> JsonObject:
    cursor = snapshot["cursor"]
    max_seq = cursor["max_seq"]
    event_id = sse_id(conversation_id, cursor)
    if event_type == "conversation_snapshot":
        return conversation_stream_event(
            event_type=event_type,
            conversation_id=conversation_id,
            event_id=event_id,
            seq=max_seq,
            content=public_snapshot(snapshot),
        )
    if previous_snapshot is None:
        raise ValueError("conversation_update events require a previous snapshot")

    delta = stream_delta(previous_snapshot, snapshot)
    return conversation_stream_event(
        event_type=event_type,
        conversation_id=conversation_id,
        event_id=event_id,
        seq=max_seq,
        content={
            "conversation_id": conversation_id,
            "cursor": snapshot["cursor"],
            "delta": delta,
        },
    )


def pending_title_until(snapshot: JsonObject) -> float:
    metadata = snapshot["conversation"]["metadata"]
    if TITLE_STATE_KEY not in metadata:
        return 0
    state = TitleState.model_validate(metadata[TITLE_STATE_KEY])
    return state.pending_until if state.pending_token is not None else 0


def has_open_goal(snapshot: JsonObject) -> bool:
    conversation = snapshot.get("conversation")
    if not isinstance(conversation, dict):
        return False
    has_active_goal = conversation.get("has_active_goal")
    if not isinstance(has_active_goal, bool):
        return False
    return has_active_goal
