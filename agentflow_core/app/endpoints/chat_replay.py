"""Reconstruct chat responses and workflow records from persisted conversation parts."""

import asyncio
from datetime import datetime, timezone
from typing import Any

from agentflow_core.app.conversations.budget_warning_service import get_for_turn
from agentflow_core.app.endpoints.shared import logger
from agentflow_core.app.endpoints.sse_event_shapes import conversation_recovery_stream_url
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.markers import artifact_marker_ids
from agentflow_core.artifacts.summarizers import artifact_title
from agentflow_core.artifacts.type_names import INTERNAL_ARTIFACT_TYPES
from agentflow_core.chat_runs.agent_chat_runtime import terminal_error_response_flags
from agentflow_core.citations.egress import expand_visible_citation_parts
from agentflow_core.conversation_management.conversation_service import ConversationService, is_stale_conversation_run
from agentflow_core.database.base import (
    AGENT_TEXT_PART_TYPE,
    CONVERSATION_RUN_TERMINAL_STATUSES,
    ConversationPartData,
    ConversationRunData,
)
from agentflow_core.observability import runtime_events
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.validation import is_exact_str
from agentflow_core.workflow_output import materialize_workflow_output


async def _agent_text_response_payload(
    conversation_id: str, root_call_id: str | None, *, error_info: dict[str, Any] | None = None
) -> dict[str, Any]:
    if not root_call_id:
        return {}
    parts = await ConversationService.get_conversation_parts(
        conversation_id,
        part_type=AGENT_TEXT_PART_TYPE,
        root_call_id=root_call_id,
    )
    assistant_parts = [
        part
        for part in sorted(parts, key=lambda p: p.seq)
        if part.part_type == AGENT_TEXT_PART_TYPE and part.call_id == root_call_id
    ]
    if error_info and (
        error_info.get("stop_reason") == "max_turns" or error_info.get("error_type") == "MaxTurnsExhaustedError"
    ):
        # A completed pre-tool segment is intermediate activity. Only a recorded partial answer or a
        # persisted error represents the result of a turn that exhausted its budget without finishing.
        assistant_parts = [
            part
            for part in assistant_parts
            if part.extra_metadata
            and (part.extra_metadata.get("partial") is True or part.extra_metadata.get("is_error") is True)
        ]
    assistant_parts = await expand_visible_citation_parts(assistant_parts, surface="agent_response")
    assistant_message = "\n\n".join((part.content or "").strip() for part in assistant_parts if part.content).strip()
    if not assistant_message:
        return {}
    final_response_parts = [
        part
        for part in assistant_parts
        if isinstance(getattr(part, "extra_metadata", None), dict) and part.extra_metadata.get("final_response") is True
    ]
    final_response_part = final_response_parts[-1] if final_response_parts else assistant_parts[-1]
    return {
        "assistant_message": assistant_message,
        "assistant_part_id": assistant_parts[-1].id if assistant_parts else None,
        "_workflow_output": materialize_workflow_output(
            assistant_message=assistant_message,
            final_response_content=final_response_part.content or "",
            final_response_metadata=getattr(final_response_part, "extra_metadata", None),
        ),
    }


async def _presented_artifacts_payload(conversation_id: str, assistant_message: str | None) -> dict[str, Any]:
    """Top-level artifacts explicitly presented by the root agent."""
    if not assistant_message:
        return {}
    artifacts = await ArtifactService.presented_artifact_descriptors(
        conversation_id,
        artifact_marker_ids(assistant_message),
    )
    if not artifacts:
        return {}
    return {"artifacts": artifacts}


# Grace window for a persisted user message that has no run row yet. The user
# message is persisted before the run row is created, so a dedup replay can
# momentarily observe a partless message for a turn that is genuinely still
# spinning up. Within this window we report it as ``running`` (the run row is
# about to appear); past it, the gap means the run row was never created — a
# crash between message persistence and run creation — so we report a
# non-running ``unknown`` status instead of wedging the message_id at
# ``in_progress: true`` forever, letting the client recover/resubmit. Sized to
# comfortably cover normal run-row creation latency without stranding a
# crashed turn for long.
NO_RUN_ROW_RUNNING_GRACE_SEC = 90


def _no_run_row_replay_status(existing_part: ConversationPartData) -> tuple[str, bool]:
    """Status for a persisted user message that has no run row yet.

    Returns ``("running", True)`` while the part is young enough that the run
    row is plausibly still being created (the message is persisted before the
    run row), and ``("unknown", False)`` once it is older than
    ``NO_RUN_ROW_RUNNING_GRACE_SEC`` — at that age the absent run row means
    the turn crashed between message persistence and run creation, so reporting
    a non-running status lets the client recover/resubmit instead of replaying
    ``in_progress: true`` forever.
    """
    started_at = existing_part.started_at
    if started_at is None:
        return "unknown", False
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    age_sec = (datetime.now(timezone.utc) - started_at).total_seconds()
    if age_sec <= NO_RUN_ROW_RUNNING_GRACE_SEC:
        return "running", True
    return "unknown", False


async def _recover_stale_replay_run(
    conversation_id: str,
    message_id: str,
    run: ConversationRunData,
) -> ConversationRunData:
    """Terminalise an abandoned run before a dedup replay reports it as in-flight.

    Without this, a run whose owning process died replays ``in_progress: true``
    on every poll forever: the status column never advances on its own, and the
    only other stale-run recovery runs inside the conversation stream, which an
    unattended caller never reads. An automated client polling this endpoint
    would then wait out its own retry budget against a run that is never coming
    back — the same wedge ``_no_run_row_replay_status`` prevents for the
    sibling case where no run row was ever created.

    Recovery is a compare-and-set on the exact revision observed, so a run that
    legitimately finishes between the read and the write keeps its own terminal
    outcome; a lost CAS re-reads rather than reporting the stale snapshot.
    """
    if not is_stale_conversation_run(run):
        return run

    recovered = await ConversationService.reap_orphaned_run(run)
    if recovered is not None:
        runtime_events.log_conversation_stale_run_recovered(logger, conversation_id, message_id, run.id, run.status)
        return recovered

    refreshed = await ConversationService.list_runs(conversation_id, message_id=message_id, limit=1)
    return refreshed[0] if refreshed else run


def _workflow_node_key_from_origin_metadata(origin_metadata: dict[str, Any] | None) -> str | None:
    if not isinstance(origin_metadata, dict):
        return None
    node_key = origin_metadata.get("node_key")
    if not isinstance(node_key, str) or not node_key or node_key != node_key.strip():
        return None
    return node_key


def _has_optional_exact_str(handle: dict[str, Any], key: str) -> bool:
    return key not in handle or is_exact_str(handle.get(key))


def _compact_action_handle(handle: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in handle.items() if value is not None}


def _workflow_action_handle_from_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    action_handle = payload.get("action_handle")
    if not isinstance(action_handle, dict):
        return None

    origin = action_handle.get("origin", "agent")
    if origin is None:
        origin = "agent"
    if not is_exact_str(origin):
        return None

    handle = _compact_action_handle({**action_handle, "origin": origin})
    kind = handle.get("kind")
    if kind == "email_message":
        if not is_exact_str(handle.get("message_id")):
            return None
        if not _has_optional_exact_str(handle, "provider") or not _has_optional_exact_str(handle, "thread_id"):
            return None
        return _compact_action_handle(
            {
                "kind": kind,
                "origin": origin,
                "provider": handle.get("provider"),
                "message_id": handle.get("message_id"),
                "thread_id": handle.get("thread_id"),
            }
        )
    if not is_exact_str(handle.get("provider")):
        return None
    if kind == "slack_message":
        if not (
            _has_optional_exact_str(handle, "ts")
            and _has_optional_exact_str(handle, "thread_ts")
            and _has_optional_exact_str(handle, "scheduled_message_id")
        ):
            return None
        has_message_ts = "ts" in handle
        has_scheduled_id = "scheduled_message_id" in handle
        if not is_exact_str(handle.get("conversation_id")) or not (has_message_ts or has_scheduled_id):
            return None
        if has_message_ts and not isinstance(handle.get("thread_ts"), str):
            handle["thread_ts"] = handle["ts"]
        return _compact_action_handle(
            {
                "kind": kind,
                "origin": origin,
                "provider": handle.get("provider"),
                "conversation_id": handle.get("conversation_id"),
                "ts": handle.get("ts"),
                "thread_ts": handle.get("thread_ts"),
                "scheduled": handle.get("scheduled"),
                "scheduled_message_id": handle.get("scheduled_message_id"),
                "scheduled_at": handle.get("scheduled_at"),
            }
        )

    return None


def _workflow_action_handles_from_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    handles: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for event in events:
        payload = event.get("content")
        if event.get("type") == "end" and isinstance(payload, dict):
            payload = payload.get("result")
        if not isinstance(payload, dict):
            continue
        handle = _workflow_action_handle_from_payload(payload)
        if not handle:
            continue
        signature = (
            handle.get("kind"),
            handle.get("provider"),
            handle.get("message_id"),
            handle.get("thread_id"),
            handle.get("conversation_id"),
            handle.get("ts"),
            handle.get("scheduled_message_id"),
        )
        if signature in seen:
            continue
        seen.add(signature)
        handles.append(handle)
    return handles


def _workflow_updated_context_from_events(
    *,
    events: list[dict[str, Any]],
    origin_metadata: dict[str, Any] | None,
    assistant_payload: dict[str, Any],
    run_status: str = "completed",
) -> dict[str, Any]:
    node_key = _workflow_node_key_from_origin_metadata(origin_metadata)
    if not node_key or run_status != "completed":
        return {}

    action_handles = _workflow_action_handles_from_events(events)
    step_output: dict[str, Any] = {}
    if "_workflow_output" in assistant_payload:
        step_output["output"] = assistant_payload["_workflow_output"]
    else:
        assistant_message = assistant_payload.get("assistant_message")
        if isinstance(assistant_message, str) and assistant_message:
            step_output["output"] = assistant_message

    if action_handles:
        step_output.update(action_handles[0])
        step_output["action"] = action_handles[0]
        step_output["actions"] = action_handles
    if not step_output:
        return {}
    return {"steps": {node_key: step_output}}


_WORKFLOW_RUN_CALL_PART_TYPES = frozenset({"tool_request", "tool_response", "sub_agent_request", "sub_agent_response"})


def _workflow_run_tool_calls(parts: list[Any]) -> list[dict[str, Any]]:
    """Every tool and sub-agent call of the run in call order, each with how it ended."""
    calls: dict[str, dict[str, Any]] = {}
    for part in sorted(parts, key=lambda part: part.seq):
        if not part.call_id or not part.tool_name:
            continue
        call = calls.setdefault(part.call_id, {"name": part.tool_name, "status": part.status})
        if part.part_type.endswith("_response") and part.status:
            call["status"] = part.status
    return list(calls.values())


async def _workflow_run_record_payload(
    conversation_id: str,
    origin_metadata: dict[str, Any] | None,
) -> dict[str, Any]:
    """For a workflow run: what it did, so the workflow engine can record it on the run step.

    - ``tool_calls``: every tool and sub-agent call, in order, with its status;
    - ``artifacts_created``: the artifacts the run created;
    - ``approval_requests``: every approval it asked the owner for and how each ended, so a denied or expired
      approval is a visible outcome rather than something only the transcript shows.
    """
    if not _workflow_node_key_from_origin_metadata(origin_metadata):
        return {}
    requests, call_parts, artifacts = await asyncio.gather(
        ArtifactService.list_approval_requests(conversation_id),
        ConversationService.get_conversation_parts(conversation_id, part_types=_WORKFLOW_RUN_CALL_PART_TYPES),
        ArtifactService.get_artifacts_by_conversation(conversation_id),
    )
    payload: dict[str, Any] = {
        "tool_calls": _workflow_run_tool_calls(call_parts),
        "artifacts_created": [
            {
                "artifact_id": artifact.id,
                "artifact_type": artifact.artifact_type,
                **({"title": title} if (title := artifact_title(artifact.content)) is not None else {}),
            }
            for artifact in artifacts
            if artifact.artifact_type not in INTERNAL_ARTIFACT_TYPES
        ],
    }
    if requests:
        payload["approval_requests"] = [
            {
                "approval_request_id": request.id,
                "tool_name": request.tool_name,
                "status": request.status.value,
            }
            for request in sorted(requests, key=lambda request: request.timestamp)
        ]
    return payload


def _public_agent_text_response_payload(assistant_payload: dict[str, Any]) -> dict[str, Any]:
    return {
        key: assistant_payload[key] for key in ("assistant_message", "assistant_part_id") if key in assistant_payload
    }


async def existing_chat_response_payload(
    conversation_id: str,
    message_id: str,
    *,
    user_id: str | None = None,
) -> JsonObject | None:
    existing_part = await ConversationService.get_conversation_part(message_id)
    if existing_part is None or existing_part.conversation_id != conversation_id:
        return None

    conversation, runs = await asyncio.gather(
        ConversationService.get_conversation(conversation_id),
        ConversationService.list_runs(conversation_id, message_id=message_id, limit=1),
    )
    run = runs[0] if runs else None
    if run is not None:
        run = await _recover_stale_replay_run(conversation_id, message_id, run)
        run_status = run.status
        in_progress = run_status not in CONVERSATION_RUN_TERMINAL_STATUSES
        root_call_id = run.root_call_id
        error_info = run.error_info if run.error_info else None
    else:
        run_status, in_progress = _no_run_row_replay_status(existing_part)
        root_call_id = None
        error_info = None
    assistant_payload = await _agent_text_response_payload(conversation_id, root_call_id, error_info=error_info)
    artifacts_payload = await _presented_artifacts_payload(
        conversation_id,
        assistant_payload.get("assistant_message"),
    )
    budget_warning = await get_for_turn(conversation_id, user_id, root_call_id) if user_id and root_call_id else None
    response = {
        "success": True,
        "events": [],
        "conversation_id": conversation_id,
        "message_id": message_id,
        "already_processed": True,
        "in_progress": in_progress,
        "run_status": run_status,
        "error": error_info,
        **terminal_error_response_flags(error_info),
        **_public_agent_text_response_payload(assistant_payload),
        **artifacts_payload,
        **await _workflow_run_record_payload(conversation_id, getattr(conversation, "origin_metadata", None)),
    }
    if budget_warning is not None:
        response["budget_warning"] = budget_warning
    if not in_progress:
        updated_context = _workflow_updated_context_from_events(
            events=[],
            origin_metadata=getattr(conversation, "origin_metadata", None),
            assistant_payload=assistant_payload,
            run_status=run_status,
        )
        if updated_context:
            response["updatedContext"] = updated_context
    return response


def _existing_chat_stream_event(existing_response: dict[str, Any]) -> dict[str, Any]:
    """Build a terminal SSE event for a retry of an already accepted chat turn."""
    conversation_id = existing_response["conversation_id"]
    message_id = existing_response["message_id"]
    content: dict[str, Any] = {
        "terminal": True,
        "conversation_id": conversation_id,
        "message_id": message_id,
        "recovery_stream": conversation_recovery_stream_url(conversation_id),
        "already_processed": True,
        "in_progress": existing_response.get("in_progress", False),
        "run_status": existing_response.get("run_status"),
        "message": "Message has already been accepted. Use the conversation stream to recover the current state.",
    }
    for key in ("assistant_message", "assistant_part_id", "error", "budget_warning"):
        if key in existing_response:
            content[key] = existing_response[key]
    return {
        "type": "stream_recovery",
        "content": content,
    }
