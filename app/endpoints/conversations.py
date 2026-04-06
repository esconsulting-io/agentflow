"""
Conversation Endpoints (canonical DB-backed UI view).

Multi-tenant aware: All endpoints require authentication and filter by tenant.
"""

import asyncio
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel

from framework.agents.agent import Agent
from framework.database.base import (
    ConversationPartData,
    is_execution_request_part_type,
    is_execution_response_part_type,
)
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.scheduling.store import (
    SCHEDULED_WAKEUP_STATUS_CANCELLED,
    SCHEDULED_WAKEUP_STATUS_COMPLETED,
    SCHEDULED_WAKEUP_STATUS_FAILED,
    cancel_scheduled_wakeup,
    get_scheduled_wakeup,
    list_scheduled_wakeups_for_conversation,
)
from framework.services.access_control_service import require_conversation_access
from framework.services.conversation_service import ConversationService

logger = get_logger()


class ScheduledWakeupResponse(BaseModel):
    """API response model for scheduled wake-up rows."""

    wakeup_id: str
    conversation_id: str
    tool_call_id: str
    note: str
    scheduled_seconds: int
    run_at: str
    status: str
    attempts: int
    max_attempts: int
    claimed_at: str | None = None
    completed_at: str | None = None
    last_error: str | None = None
    created_at: str
    updated_at: str


class ScheduledWakeupCancelResponse(BaseModel):
    """Response model for scheduled wake-up cancellation."""

    success: bool
    wakeup_id: str
    status: str
    message: str


def _to_iso(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _scheduled_wakeup_to_response(record: dict[str, Any]) -> ScheduledWakeupResponse:
    return ScheduledWakeupResponse(
        wakeup_id=str(record["wakeup_id"]),
        conversation_id=str(record["conversation_id"]),
        tool_call_id=str(record["tool_call_id"]),
        note=str(record["note"]),
        scheduled_seconds=int(record["scheduled_seconds"]),
        run_at=_to_iso(record.get("run_at")) or "",
        status=str(record["status"]),
        attempts=int(record["attempts"]),
        max_attempts=int(record["max_attempts"]),
        claimed_at=_to_iso(record.get("claimed_at")),
        completed_at=_to_iso(record.get("completed_at")),
        last_error=(str(record["last_error"]) if record.get("last_error") is not None else None),
        created_at=_to_iso(record.get("created_at")) or "",
        updated_at=_to_iso(record.get("updated_at")) or "",
    )


# ---------------------------------------------------------------------------
# UI View Builder
# ---------------------------------------------------------------------------


def _build_assistant_metadata(
    metric: Any | None,
    call_id: str | None,
) -> dict[str, Any]:
    """Build flat metadata dict for an assistant message.

    Uses only primary per-request values from custom_metrics (persisted during
    execution). Missing metric data is logged loudly so persistence/data-shape
    issues are visible and can be fixed at write-time.
    """
    if not metric:
        raise ValueError(f"Missing execution metric for assistant message metadata (call_id={call_id})")

    cm = getattr(metric, "custom_metrics", None) or {}
    required_keys = (
        "primary_model",
        "primary_total_tokens",
        "primary_context_window_size",
        "primary_context_usage_percentage",
    )
    missing_keys = [k for k in required_keys if cm.get(k) is None]
    if missing_keys:
        raise ValueError(
            "Execution metric missing primary custom_metrics "
            f"{missing_keys} (call_id={call_id} metric_id={getattr(metric, 'metric_id', None)} "
            f"conversation_id={getattr(metric, 'conversation_id', None)})"
        )

    result = {
        "model": cm.get("primary_model"),
        "tokens": cm.get("primary_total_tokens"),
        "cost": getattr(metric, "total_cost", None),
        "duration": getattr(metric, "duration_ms", None),
        "context_window_size": cm.get("primary_context_window_size"),
        "context_usage_percentage": cm.get("primary_context_usage_percentage"),
    }
    reasoning = cm.get("primary_reasoning_effort")
    if reasoning is not None:
        result["reasoning_effort"] = reasoning
    return result


def _build_timeline_from_parts(
    *,
    parts: list[ConversationPartData],
    metrics: list[Any],
    attachments: list[Any] | None = None,
    conversation_metadata: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build UI-ready messages from conversation_parts rows.

    The parts list contains ALL parts for a conversation, ordered by seq.
    Root-level parts (parent_call_id IS NULL) are user messages and agent
    text segments. Tool/sub-agent execution parts have parent_call_id set
    to the agent's call_id, so they appear in children_by_parent.
    """
    if not parts:
        return []

    def _to_timestamp_ms(*candidates: Any) -> int:
        for value in candidates:
            if value is None:
                continue
            if isinstance(value, datetime):
                # Conversation parts persist naive UTC datetimes. Treat naive values
                # as UTC so timestamp math is deterministic across host timezones.
                dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
                ts = dt.timestamp()
                if ts > 0:
                    return int(ts * 1000)
                continue
            if isinstance(value, (int, float)):
                if value <= 0:
                    continue
                return int(value if value > 10_000_000_000 else value * 1000)
            ts_getter = getattr(value, "timestamp", None)
            if callable(ts_getter):
                try:
                    ts = float(ts_getter())
                except (TypeError, ValueError):
                    continue
                if ts > 0:
                    return int(ts * 1000)
        return 0

    # Group attachments by part_id
    attachments_by_id: dict[str, list[dict[str, Any]]] = {}
    for att in attachments or []:
        att_key = getattr(att, "part_id", None)
        if att_key:
            if att_key not in attachments_by_id:
                attachments_by_id[att_key] = []
            attachments_by_id[att_key].append(
                {
                    "file_id": att.attachment_id,
                    "original_name": att.filename,
                    "file_type": att.file_type,
                    "file_size": att.file_size,
                    "estimated_tokens": att.metadata.get("estimated_tokens") if att.metadata else None,
                    "summary": att.metadata.get("summary") if att.metadata else None,
                }
            )

    metrics_by_call_id: dict[str, Any] = {m.call_id: m for m in metrics}

    # Separate root-level parts (parent_call_id IS NULL) from nested parts.
    # Root-level = user parts + agent text segments.
    # Nested = execution request/response parts under agent/sub-agent call_ids
    #          plus sub-agent internal user/agent parts.
    root_parts: list[ConversationPartData] = []
    children_by_parent: dict[str, list[ConversationPartData]] = {}
    response_parts_by_call_id: dict[str, ConversationPartData] = {}
    for p in parts:
        if p.parent_call_id is None:
            root_parts.append(p)
        else:
            children_by_parent.setdefault(p.parent_call_id, []).append(p)
        if is_execution_response_part_type(p.part_type) and isinstance(p.call_id, str) and p.call_id.strip():
            response_parts_by_call_id[p.call_id] = p

    system_generated_conversation = bool((conversation_metadata or {}).get("system_generated"))

    def _is_background_agent_part(part: ConversationPartData) -> bool:
        if part.part_type != "agent":
            return False
        extra = getattr(part, "extra_metadata", None) or {}
        return bool(extra.get("background"))

    def _part_sort_key(p: ConversationPartData) -> tuple[int, int, str]:
        return (
            int(p.seq) if p.seq is not None else 0,
            int(p.started_at.timestamp() * 1000) if p.started_at else 0,
            str(getattr(p, "part_id", "")),
        )

    def _call_type(part_type: str) -> str:
        if part_type in {"sub_agent_request", "sub_agent_response"}:
            return "sub_agent"
        if part_type in {"tool_request", "tool_response"}:
            return "tool"
        return part_type

    first_user_part_id = next(
        (p.part_id for p in sorted(root_parts, key=_part_sort_key) if p.part_type == "user"),
        None,
    )

    # Group root-level parts into "turns".
    # A turn starts with a user part and collects subsequent non-user parts until
    # the next user part, except background completion parts which are emitted as
    # standalone assistant turns to preserve chronological UX.
    turns: list[list[ConversationPartData]] = []
    current_turn: list[ConversationPartData] = []
    for p in sorted(root_parts, key=_part_sort_key):
        if p.part_type == "user":
            if current_turn:
                turns.append(current_turn)
            current_turn = [p]
        elif _is_background_agent_part(p):
            if current_turn:
                turns.append(current_turn)
                current_turn = []
            turns.append([p])
        else:
            current_turn.append(p)
    if current_turn:
        turns.append(current_turn)

    def _tool_events(
        ep: ConversationPartData,
        *,
        start_seq_override: int | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Build start/delta/end/error events for an execution request part.

        IMPORTANT: Nested tools/sub-agents (inside a sub-agent) persist their own local `seq`
        values starting at 0. On page reload, those raw seq values can cause nested output to
        appear *before* the parent tool/sub-agent START in the timeline. To preserve the true
        order (parent START -> nested output -> parent END), we rebase nested children onto a
        monotonically increasing seq stream anchored at the parent's START seq.

        Returns (events, next_seq_cursor).
        """
        events: list[dict[str, Any]] = []
        response_part = (
            response_parts_by_call_id.get(ep.call_id) if isinstance(ep.call_id, str) and ep.call_id.strip() else None
        )
        dm = ep.display_metadata or {}
        display_label = dm.get("label") or dm.get("display_name") or ep.tool_name
        call_type = _call_type(ep.part_type)
        input_payload = ep.input_data if isinstance(ep.input_data, dict) else {}
        is_non_blocking = input_payload.get("blocking") is False
        execution_status = response_part.status if response_part is not None else ep.status

        # For top-level executions (children of the root agent), ep.seq is already in the root
        # agent's global seq space (assigned from the parent ExecutionContext). For nested executions
        # (inside a sub-agent), we override start seq to keep correct ordering on reload.
        start_seq = start_seq_override if start_seq_override is not None else (ep.seq if ep.seq is not None else 0)
        seq_cursor = start_seq

        events.append(
            {
                "type": "start",
                "call_id": ep.call_id,
                "parent_call_id": ep.parent_call_id,
                "root_call_id": ep.root_call_id or ep.call_id,
                "content": {"input": ep.input_data},
                "display_config": {
                    "icon": dm.get("icon"),
                    "icon_color": dm.get("icon_color"),
                    "animation_type": dm.get("animation_type"),
                    "title": display_label,
                },
                "metadata": {
                    "display_name": display_label,
                    "label": dm.get("label"),
                    "content_type": dm.get("content_type"),
                    "non_blocking": is_non_blocking,
                    "execution_status": execution_status,
                    "show_prompt_to_user": dm.get("show_prompt_to_user", False),
                    "show_in_timeline": dm.get("show_in_timeline", True),
                    "show_in_panel": dm.get("show_in_panel", False),
                    "source_type": dm.get("source_type"),
                },
                "timestamp": ep.started_at.isoformat() if ep.started_at else None,
                "call_type": call_type,
                "call_name": ep.tool_name,
                "seq": start_seq,
            }
        )
        seq_cursor += 1

        def _child_sort_key(cp: ConversationPartData) -> tuple[int, str]:
            # Prefer local seq ordering (within a sub-agent), fall back to started_at for determinism.
            # Use isoformat string to keep comparable even when started_at is None.
            return (
                int(cp.seq) if isinstance(cp.seq, int) else 0,
                (cp.started_at.isoformat() if cp.started_at else ""),
            )

        # Emit nested children (sub-agent text segments + nested tools) rebased after START.
        if ep.call_id and ep.call_id in children_by_parent:
            for child in sorted(children_by_parent[ep.call_id], key=_child_sort_key):
                child_extra = getattr(child, "extra_metadata", None) or {}
                interaction_event_type = child_extra.get("interaction_event_type")
                if not isinstance(interaction_event_type, str) or not interaction_event_type:
                    # Backward compatibility for pre-rename persisted records.
                    interaction_event_type = child_extra.get("approval_event_type")
                if child.part_type == "agent" and isinstance(interaction_event_type, str) and interaction_event_type:
                    interaction_payload = child_extra.get("interaction_payload")
                    if interaction_payload is None:
                        # Backward compatibility for pre-rename persisted records.
                        interaction_payload = child_extra.get("approval_payload")
                    events.append(
                        {
                            "type": interaction_event_type,
                            "call_id": ep.call_id,
                            "parent_call_id": ep.parent_call_id,
                            "root_call_id": ep.root_call_id or ep.call_id,
                            "content": interaction_payload or {},
                            "timestamp": child.started_at.isoformat() if child.started_at else None,
                            "call_type": call_type,
                            "call_name": ep.tool_name,
                            "seq": seq_cursor,
                        }
                    )
                    seq_cursor += 1
                elif child.part_type == "agent" and child.content:
                    # Lift sub-agent text segments into the visible container.
                    # For DB storage, sub-agent text segments use parent_call_id=self.call_id,
                    # but streaming emits them with parent_call_id=ep.parent_call_id.
                    child_metadata: dict[str, Any] = {}
                    if child_extra.get("content_type"):
                        child_metadata["content_type"] = child_extra.get("content_type")
                    if "show_in_timeline" in child_extra:
                        child_metadata["show_in_timeline"] = child_extra.get("show_in_timeline")
                    events.append(
                        {
                            "type": "delta",
                            "call_id": ep.call_id,
                            "parent_call_id": ep.parent_call_id,
                            "root_call_id": ep.root_call_id or ep.call_id,
                            "content": child.content,
                            "metadata": child_metadata or None,
                            "timestamp": child.started_at.isoformat() if child.started_at else None,
                            "call_type": call_type,
                            "call_name": ep.tool_name,
                            "seq": seq_cursor,
                        }
                    )
                    seq_cursor += 1
                elif is_execution_request_part_type(child.part_type):
                    nested_events, seq_cursor = _tool_events(child, start_seq_override=seq_cursor)
                    events.extend(nested_events)
                elif child.part_type == "user" and child.content and child_extra.get("injected"):
                    events.append(
                        {
                            "type": "message",
                            "role": "injected_user",
                            "content": child.content,
                            "call_id": ep.call_id,
                            "parent_call_id": ep.parent_call_id,
                            "root_call_id": ep.root_call_id or ep.call_id,
                            "timestamp": child.started_at.isoformat() if child.started_at else None,
                            "call_type": call_type,
                            "call_name": ep.tool_name,
                            "seq": seq_cursor,
                            "metadata": {
                                "source": child_extra.get("source", "parent_agent"),
                                "source_agent_name": child_extra.get("source_agent_name"),
                                "injected": True,
                            },
                        }
                    )
                    seq_cursor += 1

        # End / error event must come after ALL nested content.
        end_seq = seq_cursor
        seq_cursor += 1

        terminal_part = response_part or ep
        if terminal_part.status == "completed" and terminal_part.completed_at:
            events.append(
                {
                    "type": "end",
                    "call_id": ep.call_id,
                    "parent_call_id": ep.parent_call_id,
                    "root_call_id": ep.root_call_id or ep.call_id,
                    "content": terminal_part.output_data,
                    "display_config": {
                        "icon": dm.get("icon"),
                        "icon_color": dm.get("icon_color"),
                        "title": display_label,
                        "duration_ms": terminal_part.duration_ms,
                    },
                    "metadata": {
                        "display_name": display_label,
                        "label": dm.get("label"),
                        "content_type": dm.get("content_type"),
                        "non_blocking": is_non_blocking,
                        "execution_status": execution_status,
                    },
                    "timestamp": terminal_part.completed_at.isoformat(),
                    "call_type": call_type,
                    "call_name": ep.tool_name,
                    "seq": end_seq,
                }
            )
        elif terminal_part.status == "failed" and terminal_part.error_info:
            events.append(
                {
                    "type": "error",
                    "call_id": ep.call_id,
                    "parent_call_id": ep.parent_call_id,
                    "root_call_id": ep.root_call_id or ep.call_id,
                    "content": terminal_part.error_info,
                    "display_config": {
                        "icon": "exclamation-circle",
                        "title": ep.tool_name,
                        "duration_ms": terminal_part.duration_ms,
                    },
                    "metadata": {
                        "display_name": display_label,
                        "label": dm.get("label"),
                        "non_blocking": is_non_blocking,
                        "execution_status": execution_status,
                    },
                    "timestamp": (terminal_part.completed_at or terminal_part.started_at).isoformat()
                    if (terminal_part.completed_at or terminal_part.started_at)
                    else None,
                    "call_type": call_type,
                    "call_name": ep.tool_name,
                    "seq": end_seq,
                }
            )
        elif terminal_part.status == "cancelled":
            events.append(
                {
                    "type": "end",
                    "call_id": ep.call_id,
                    "parent_call_id": ep.parent_call_id,
                    "root_call_id": ep.root_call_id or ep.call_id,
                    "content": terminal_part.output_data or {"cancelled": True},
                    "display_config": {
                        "icon": dm.get("icon"),
                        "icon_color": dm.get("icon_color"),
                        "title": display_label,
                        "duration_ms": terminal_part.duration_ms,
                    },
                    "metadata": {
                        "display_name": "Cancelled",
                        "label": dm.get("label"),
                        "non_blocking": is_non_blocking,
                        "execution_status": execution_status,
                    },
                    "timestamp": (terminal_part.completed_at or terminal_part.started_at).isoformat()
                    if (terminal_part.completed_at or terminal_part.started_at)
                    else None,
                    "call_type": call_type,
                    "call_name": ep.tool_name,
                    "seq": end_seq,
                }
            )

        return events, seq_cursor

    ui_messages: list[dict[str, Any]] = []

    for turn_parts in turns:
        sc_events: list[dict[str, Any]] = []
        non_sc_parts: list[ConversationPartData] = []
        for p in turn_parts:
            if p.part_type == "system_context":
                sc_extra = getattr(p, "extra_metadata", None) or {}
                sc_events.append(
                    {
                        "type": "event",
                        "id": p.part_id,
                        "role": "event",
                        "content": str(sc_extra.get("trigger_display", "System update")),
                        "timestamp": _to_timestamp_ms(p.started_at, p.completed_at),
                        "seq": p.seq,
                        "metadata": {"trigger_type": str(sc_extra.get("trigger_type", "system_context"))},
                    }
                )
            else:
                non_sc_parts.append(p)
        if not non_sc_parts:
            ui_messages.extend(sc_events)
            continue
        turn_parts = non_sc_parts
        ui_messages.extend(sc_events)

        user_part = turn_parts[0] if turn_parts and turn_parts[0].part_type == "user" else None
        all_agent_parts = [p for p in turn_parts if p.part_type == "agent"]
        reasoning_agent_parts = [
            p
            for p in all_agent_parts
            if ((getattr(p, "extra_metadata", None) or {}).get("content_type") == "reasoning")
        ]
        agent_parts = [
            p
            for p in all_agent_parts
            if ((getattr(p, "extra_metadata", None) or {}).get("content_type") != "reasoning")
        ]

        # Emit user message
        if user_part:
            user_extra = getattr(user_part, "extra_metadata", None) or {}
            hide_system_seed = (
                system_generated_conversation
                and user_part.part_id == first_user_part_id
                and bool(user_extra.get("hidden"))
            )
            if hide_system_seed:
                user_part = None
            elif bool(user_extra.get("ui_hidden")):
                ts_ms = _to_timestamp_ms(user_part.started_at, user_part.completed_at)
                trigger_type = str(user_extra.get("trigger_type") or "background_followup")
                trigger_display = str(user_extra.get("trigger_display") or "System event")
                event_msg: dict[str, Any] = {
                    "type": "event",
                    "id": user_part.part_id,
                    "role": "event",
                    "content": trigger_display,
                    "timestamp": ts_ms,
                    "seq": user_part.seq,
                    "metadata": {
                        "ui_hidden": True,
                        "trigger_type": trigger_type,
                    },
                }
                ui_messages.append(event_msg)
            else:
                ts_ms = _to_timestamp_ms(user_part.started_at, user_part.completed_at)
                user_msg: dict[str, Any] = {
                    "type": "message",
                    "id": user_part.part_id,
                    "role": "user",
                    "content": user_part.content or "",
                    "timestamp": ts_ms,
                    "seq": user_part.seq,
                    "metadata": {},
                }
                if user_part.part_id in attachments_by_id:
                    user_msg["attachments"] = attachments_by_id[user_part.part_id]
                ui_messages.append(user_msg)

        # Build assistant message with unifiedEvents
        if not all_agent_parts:
            continue

        root_call_id = all_agent_parts[0].call_id
        metric = metrics_by_call_id.get(root_call_id) if root_call_id else None
        full_content = "\n\n".join(p.content for p in agent_parts if p.content)
        reasoning_summary = "\n\n".join(p.content for p in reasoning_agent_parts if p.content)
        last_agent = all_agent_parts[-1]
        ts_ms = _to_timestamp_ms(
            last_agent.started_at,
            last_agent.completed_at,
            getattr(metric, "timestamp", None),
        )

        has_background_agent = any(_is_background_agent_part(ap) for ap in all_agent_parts)
        is_cancelled_root = any((ap.status or "") == "cancelled" for ap in all_agent_parts)
        error_agent_parts = [
            ap for ap in agent_parts if bool((getattr(ap, "extra_metadata", None) or {}).get("is_error"))
        ]
        is_error_root = bool(error_agent_parts)

        # Collect tool/sub-agent execution parts that are direct children of this agent.
        # These have parent_call_id = root_call_id (the agent's call_id).
        # Background completion turns are standalone assistant messages and should not
        # rehydrate previous tool containers from the original call graph.
        exec_parts: list[ConversationPartData] = []
        if not has_background_agent:
            exec_parts = children_by_parent.get(root_call_id, []) if root_call_id else []
            exec_parts = [p for p in exec_parts if is_execution_request_part_type(p.part_type)]

        unified_events: list[dict[str, Any]] = []

        # Agent start event (only when there are tool calls or multiple text segments)
        has_execution = bool(exec_parts)
        if root_call_id and (has_execution or len(all_agent_parts) > 1):
            first_part = all_agent_parts[0]
            # Compute the earliest seq across ALL events (text segments + execution parts).
            # When the LLM calls tools without generating text first, the first text segment
            # has a high seq (from a later iteration) while execution parts have a low seq.
            # The agent START must precede everything.
            all_seqs = [ap.seq for ap in all_agent_parts if ap.seq is not None]
            all_seqs.extend(ep.seq for ep in exec_parts if ep.seq is not None)
            min_seq = min(all_seqs) if all_seqs else (first_part.seq if first_part.seq else 0)
            agent_start_seq = min_seq - 1 if min_seq > 0 else 0
            unified_events.append(
                {
                    "type": "start",
                    "call_id": root_call_id,
                    "parent_call_id": None,
                    "root_call_id": root_call_id,
                    "content": {},
                    "metadata": {"display_name": "Assistant"},
                    "timestamp": first_part.started_at.isoformat() if first_part.started_at else None,
                    "call_type": "agent",
                    "call_name": "Assistant",
                    "seq": agent_start_seq,
                }
            )

        # Agent text + reasoning segments as delta events
        for ap in all_agent_parts:
            if not ap.content:
                continue
            ap_extra = getattr(ap, "extra_metadata", None) or {}
            is_reasoning = ap_extra.get("content_type") == "reasoning"
            event: dict[str, Any] = {
                "type": "delta",
                "call_id": root_call_id,
                "parent_call_id": None,
                "root_call_id": root_call_id,
                "content": ap.content,
                "timestamp": ap.started_at.isoformat() if ap.started_at else None,
                "call_type": "agent",
                "call_name": "Assistant",
                "seq": ap.seq,
            }
            if is_reasoning:
                event["metadata"] = {
                    "content_type": "reasoning",
                    "show_in_timeline": bool(ap_extra.get("show_in_timeline", False)),
                }
            unified_events.append(event)

        # Tool/sub-agent execution events (recursive via _tool_events)
        for ep in exec_parts:
            tool_events, _ = _tool_events(ep)
            unified_events.extend(tool_events)

        # Agent terminal event - seq must come after ALL events (text + execution).
        # Cancelled roots may have no text/tool events, but must still emit a terminal event
        # so the UI preserves the assistant turn as a first-class cancelled response.
        should_emit_terminal = bool(root_call_id and (has_execution or len(all_agent_parts) > 1 or is_cancelled_root))
        if should_emit_terminal:
            max_seq = 0
            for ev in unified_events:
                ev_seq = ev.get("seq")
                if isinstance(ev_seq, int) and ev_seq > max_seq:
                    max_seq = ev_seq
            agent_end_seq = max_seq + 1
            terminal_metadata: dict[str, Any]
            terminal_content: dict[str, Any]
            if is_cancelled_root:
                terminal_metadata = {
                    "display_name": "Cancelled",
                    "icon": "x_circle",
                    "execution_status": "cancelled",
                }
                terminal_content = {"result": full_content, "cancelled": True}
            else:
                terminal_metadata = {"display_name": "Assistant", "icon": "check_circle"}
                terminal_content = {"result": full_content}
            unified_events.append(
                {
                    "type": "end",
                    "call_id": root_call_id,
                    "parent_call_id": None,
                    "root_call_id": root_call_id,
                    "content": terminal_content,
                    "metadata": terminal_metadata,
                    "timestamp": last_agent.started_at.isoformat() if last_agent.started_at else None,
                    "call_type": "agent",
                    "call_name": "Assistant",
                    "seq": agent_end_seq,
                }
            )

        # Sort unified events by seq for deterministic ordering
        unified_events.sort(key=lambda e: (e.get("seq", 0), 0 if e.get("type") == "start" else 1))

        # Background completion turns are written by the batch processor, but they
        # still reference the originating root_call_id. Reuse that execution metric
        # when available so model/tokens/context stats render consistently.
        # If metrics are missing for a background turn, avoid 500s.
        if has_background_agent:
            if metric is not None:
                try:
                    asst_metadata = _build_assistant_metadata(metric, root_call_id)
                except ValueError:
                    asst_metadata = {}
            else:
                asst_metadata = {}
        else:
            try:
                asst_metadata = _build_assistant_metadata(metric, root_call_id)
            except ValueError as e:
                user_extra = getattr(user_part, "extra_metadata", None) or {}
                if bool(user_extra.get("ui_hidden")):
                    logger.debug("Missing execution metric for assistant turn (call_id=%s): %s", root_call_id, e)
                else:
                    logger.warning("Missing execution metric for assistant turn (call_id=%s): %s", root_call_id, e)
                asst_metadata = {}

        if is_error_root:
            error_extra = getattr(error_agent_parts[-1], "extra_metadata", None) or {}
            asst_metadata["is_error"] = True
            if error_extra.get("error_type"):
                asst_metadata["error_type"] = error_extra.get("error_type")
            if error_extra.get("error_message"):
                asst_metadata["error_message"] = error_extra.get("error_message")

        asst_msg: dict[str, Any] = {
            "type": "message",
            "id": last_agent.part_id,
            "role": "assistant",
            "content": full_content,
            "timestamp": ts_ms,
            "seq": last_agent.seq,
            "metadata": asst_metadata,
            "unifiedEvents": unified_events,
        }
        if reasoning_summary:
            asst_msg["reasoningSummary"] = reasoning_summary
        ui_messages.append(asst_msg)

    ui_messages.sort(
        key=lambda m: (
            int(m.get("seq") or 0),
            int(m.get("timestamp") or 0),
            str(m.get("id") or ""),
        )
    )
    return ui_messages


# Router with authentication required for all routes
router = APIRouter(
    prefix="/api/conversations",
    tags=["conversations"],
)


@router.get("")
async def list_all_conversations(
    current_user: Auth0User = Depends(get_current_user),
    limit: int = Query(50, ge=1, le=100, description="Number of conversations to return"),
    offset: int = Query(0, ge=0, description="Number of conversations to skip"),
    agent_id: str | None = Query(None, description="Filter by agent ID"),
):
    """
    List all conversations with pagination (tenant-scoped).

    Returns conversation summaries for sidebar display filtered by authenticated user's tenant.

    Requires authentication.
    """
    try:
        conversations = await ConversationService.list_conversations(
            user_id=current_user.auth0_user_id, limit=limit, offset=offset, agent_id=agent_id
        )

        return {
            "conversations": [
                {
                    "conversation_id": conv.conversation_id,
                    "title": conv.title or "New Conversation",
                    "agent_id": conv.agent_id,
                    "user_id": conv.user_id,
                    "created_at": conv.created_at.isoformat(),
                    "updated_at": conv.updated_at.isoformat(),
                    "is_active": conv.is_active,
                }
                for conv in conversations
            ],
            "total": len(conversations),
            "limit": limit,
            "offset": offset,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing conversations: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list conversations") from e


@router.get("/{conversation_id}/timeline")
async def get_conversation_timeline(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Get a canonical UI-ready conversation timeline.

    Returns:
    - user-visible messages ordered by seq
    - timeline events (tool/sub-agent containers) attached per assistant message, ordered by seq
    """
    try:
        await require_conversation_access(
            conversation_id,
            current_user.auth0_user_id,
        )

        conversation = await ConversationService.get_conversation(conversation_id)
        if not conversation:
            raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")

        db = await get_database()
        metrics, attachments, conv_parts = await asyncio.gather(
            db.get_conversation_metrics(conversation_id),
            db.get_conversation_attachments(conversation_id),
            ConversationService.get_conversation_parts(conversation_id, limit=None),
        )
        ui_messages = _build_timeline_from_parts(
            parts=conv_parts,
            metrics=metrics,
            attachments=attachments,
            conversation_metadata=conversation.metadata,
        )

        return {
            "conversation": {
                "id": conversation.conversation_id,
                "title": conversation.title,
                "agent_id": conversation.agent_id,
                "created_at": conversation.created_at.isoformat(),
                "updated_at": conversation.updated_at.isoformat(),
                "is_active": conversation.is_active,
                "metadata": conversation.metadata,
            },
            "messages": ui_messages,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error retrieving UI view for conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to retrieve conversation timeline") from e


@router.get("/{conversation_id}/llm-format")
async def get_conversation_llm_format(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Get conversation history in the exact format passed to the LLM.

    This endpoint returns the conversation messages exactly as they would be
    formatted and sent to the LLM, including:
    - System messages
    - User messages
    - Assistant messages with tool calls
    - Tool response messages

    Additionally, it reconstructs the conversation state at each turn to show
    what context was available when each message was generated.

    This is useful for debugging and understanding what context the LLM receives.

    Args:
        conversation_id: The unique conversation identifier

    Returns:
        Complete conversation debug information including:
        - Final conversation state (all messages)
        - Per-turn context (what was passed to agent for each message)
    """
    try:
        await require_conversation_access(
            conversation_id,
            current_user.auth0_user_id,
        )

        conv_parts, llm_history = await asyncio.gather(
            ConversationService.get_conversation_parts(conversation_id, limit=None),
            Agent._rebuild_llm_history_from_parts(conversation_id, parent_call_id=None),
        )
        llm_messages = []
        for h in llm_history:
            role = h.get("role")
            if hasattr(role, "value"):
                role = role.value
            llm_messages.append(
                {
                    "role": role,
                    "content": h.get("content", ""),
                    **({"tool_calls": h["tool_calls"]} if "tool_calls" in h else {}),
                    **({"tool_call_id": h["tool_call_id"]} if "tool_call_id" in h else {}),
                    **({"name": h["name"]} if "name" in h else {}),
                }
            )

        raw_parts = [
            {
                "part_id": p.part_id,
                "part_type": p.part_type,
                "seq": p.seq,
                "content": p.content,
                "input_data": p.input_data,
                "call_id": p.call_id,
                "parent_call_id": p.parent_call_id,
                "tool_name": p.tool_name,
                "status": p.status,
                "enrichment_data": p.enrichment_data,
            }
            for p in conv_parts
        ]

        return {
            "conversation_id": conversation_id,
            "source": "conversation_parts",
            "message_count": len(llm_messages),
            "final_state": {
                "messages": llm_messages,
                "note": "Reconstructed from conversation_parts",
            },
            "raw_parts": raw_parts,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error retrieving LLM format for conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to retrieve conversation LLM format") from e


@router.get(
    "/{conversation_id}/scheduled-wakeups",
    response_model=list[ScheduledWakeupResponse],
)
async def list_conversation_scheduled_wakeups(
    conversation_id: str = Path(..., description="The conversation ID"),
    include_terminal: bool = Query(
        default=False,
        description="Include completed/failed/cancelled wake-ups in results.",
    ),
    limit: int = Query(50, ge=1, le=200, description="Number of wake-ups to return"),
    offset: int = Query(0, ge=0, description="Number of wake-ups to skip"),
    current_user: Auth0User = Depends(get_current_user),
) -> list[ScheduledWakeupResponse]:
    """List scheduled wake-ups for a conversation."""
    await require_conversation_access(
        conversation_id,
        current_user.auth0_user_id,
    )
    wakeups = await list_scheduled_wakeups_for_conversation(
        conversation_id=conversation_id,
        include_terminal=include_terminal,
        limit=limit,
        offset=offset,
    )
    return [_scheduled_wakeup_to_response(record) for record in wakeups]


@router.post(
    "/{conversation_id}/scheduled-wakeups/{wakeup_id}/cancel",
    response_model=ScheduledWakeupCancelResponse,
)
async def cancel_conversation_scheduled_wakeup(
    conversation_id: str = Path(..., description="The conversation ID"),
    wakeup_id: str = Path(..., description="Scheduled wake-up ID"),
    current_user: Auth0User = Depends(get_current_user),
) -> ScheduledWakeupCancelResponse:
    """Cancel a scheduled wake-up for a conversation."""
    await require_conversation_access(
        conversation_id,
        current_user.auth0_user_id,
    )

    wakeup = await get_scheduled_wakeup(
        wakeup_id=wakeup_id,
        conversation_id=conversation_id,
    )
    if not wakeup:
        raise HTTPException(status_code=404, detail=f"Scheduled wake-up {wakeup_id} not found")

    current_status = str(wakeup.get("status") or "")
    if current_status == SCHEDULED_WAKEUP_STATUS_CANCELLED:
        return ScheduledWakeupCancelResponse(
            success=True,
            wakeup_id=wakeup_id,
            status=SCHEDULED_WAKEUP_STATUS_CANCELLED,
            message="Scheduled wake-up already cancelled",
        )
    if current_status in {
        SCHEDULED_WAKEUP_STATUS_COMPLETED,
        SCHEDULED_WAKEUP_STATUS_FAILED,
    }:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot cancel scheduled wake-up in terminal state '{current_status}'",
        )

    cancelled = await cancel_scheduled_wakeup(
        wakeup_id=wakeup_id,
        conversation_id=conversation_id,
        reason=f"Cancelled by user request ({current_user.auth0_user_id})",
    )
    if not cancelled:
        refreshed = await get_scheduled_wakeup(
            wakeup_id=wakeup_id,
            conversation_id=conversation_id,
        )
        refreshed_status = str((refreshed or {}).get("status") or "unknown")
        if refreshed_status == SCHEDULED_WAKEUP_STATUS_CANCELLED:
            return ScheduledWakeupCancelResponse(
                success=True,
                wakeup_id=wakeup_id,
                status=SCHEDULED_WAKEUP_STATUS_CANCELLED,
                message="Scheduled wake-up already cancelled",
            )
        raise HTTPException(
            status_code=409,
            detail=f"Cannot cancel scheduled wake-up in state '{refreshed_status}'",
        )

    logger.info(
        "Cancelled scheduled wake-up",
        extra={
            "conversation_id": conversation_id,
            "wakeup_id": wakeup_id,
            "user_id": current_user.auth0_user_id,
        },
    )
    return ScheduledWakeupCancelResponse(
        success=True,
        wakeup_id=wakeup_id,
        status=SCHEDULED_WAKEUP_STATUS_CANCELLED,
        message="Scheduled wake-up cancelled",
    )


@router.delete("/{conversation_id}")
async def delete_conversation(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Delete a conversation and all associated data.

    Deletes:
    - Conversation metadata
    - All messages
    - All tool calls
    - All execution metrics
    - All attachments

    Args:
        conversation_id: The unique conversation identifier

    Returns:
        Success confirmation
    """
    try:
        await require_conversation_access(
            conversation_id,
            current_user.auth0_user_id,
        )

        success = await ConversationService.delete_conversation(conversation_id)

        if not success:
            raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")

        return {"success": True, "conversation_id": conversation_id, "message": "Conversation deleted successfully"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete conversation") from e


@router.put("/{conversation_id}")
async def update_conversation(
    conversation_id: str = Path(..., description="The conversation ID"),
    updates: dict[str, Any] | None = None,
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Update conversation metadata.

    Supports updating:
    - title
    - is_active (for archiving)
    - metadata

    Args:
        conversation_id: The unique conversation identifier
        updates: Dictionary of fields to update

    Returns:
        Updated conversation data
    """
    try:
        await require_conversation_access(
            conversation_id,
            current_user.auth0_user_id,
        )

        if not updates:
            raise HTTPException(status_code=400, detail="No updates provided")

        updated_conv = await ConversationService.update_conversation(
            conversation_id,
            title=updates.get("title"),
            is_active=updates.get("is_active"),
            metadata=updates.get("metadata"),
        )

        if not updated_conv:
            raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")

        return {
            "success": True,
            "conversation": {
                "id": updated_conv.conversation_id,
                "title": updated_conv.title,
                "is_active": updated_conv.is_active,
                "updated_at": updated_conv.updated_at.isoformat(),
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update conversation") from e
