"""Typed event union for agent SSE streams.

The server emits a small set of wire types (`start`, `delta`, `end`, `error`,
`approval_*`) with role information packed into `content`. The SDK projects
those wire events into a richer semantic union so callers can pattern-match
on `TextDelta`, `ToolCallStarted`, `FinalResponse`, etc.

Anything we don't recognize falls through as `RawEvent` so consumers never
get surprised by a new server-side event type.
"""

from __future__ import annotations

from datetime import datetime
import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class _Base(BaseModel):
    """Shared fields on every typed event."""

    model_config = ConfigDict(extra="allow")

    call_id: str
    parent_call_id: str | None = None
    root_call_id: str | None = None
    seq: int | None = None
    timestamp: datetime | None = None
    raw: dict[str, Any] = Field(default_factory=dict, repr=False)


class TextDelta(_Base):
    """Streaming text chunk from the agent's LLM."""

    type: Literal["text_delta"] = "text_delta"
    text: str


class ReasoningDelta(_Base):
    """Streaming reasoning-summary chunk from the agent's LLM."""

    type: Literal["reasoning_delta"] = "reasoning_delta"
    text: str
    reasoning_summary_index: int | None = None
    reasoning_item_id: str | None = None


class ToolCallStarted(_Base):
    """A tool call has begun execution."""

    type: Literal["tool_call_started"] = "tool_call_started"
    name: str
    arguments: Any = None


class ToolCallCompleted(_Base):
    """A tool call has finished. `result` is the tool's return value."""

    type: Literal["tool_call_completed"] = "tool_call_completed"
    name: str
    result: Any = None
    duration_ms: int | None = None


class SubAgentStarted(_Base):
    """A sub-agent has begun execution."""

    type: Literal["subagent_started"] = "subagent_started"
    subagent: str
    input: Any = None


class SubAgentCompleted(_Base):
    """A sub-agent has finished. `result` is its return value."""

    type: Literal["subagent_completed"] = "subagent_completed"
    subagent: str
    result: Any = None
    duration_ms: int | None = None


class AgentStarted(_Base):
    """The root agent run has begun."""

    type: Literal["agent_started"] = "agent_started"
    agent: str
    input: Any = None


class FinalResponse(_Base):
    """The root agent run has finished. `text` aggregates visible streamed deltas."""

    type: Literal["final_response"] = "final_response"
    agent: str | None = None
    text: str = ""
    result: Any = None
    reasoning_summary: str | None = None
    metrics: dict[str, Any] = Field(default_factory=dict)


class ApprovalRequired(_Base):
    """A tool requires human approval to proceed."""

    type: Literal["approval_required"] = "approval_required"
    approval_id: str
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    timeout: float | None = None
    conversation_id: str | None = None


class ApprovalResolved(_Base):
    """An approval request transitioned to a non-required state.

    `pending` is emitted while the request is still awaiting a decision; the
    other values are terminal.
    """

    type: Literal["approval_resolved"] = "approval_resolved"
    approval_id: str | None = None
    decision: Literal["pending", "approved", "denied", "modified", "timeout", "bypassed", "escalated"]
    reason: str | None = None


class ErrorEvent(_Base):
    """The agent run raised an error."""

    type: Literal["error"] = "error"
    message: str
    code: str | None = None


class RawEvent(_Base):
    """Fallback for wire events the SDK does not yet model semantically."""

    type: Literal["raw"] = "raw"
    wire_type: str
    content: Any = None
    metadata: dict[str, Any] = Field(default_factory=dict)


Event = Annotated[
    (
        TextDelta
        | ReasoningDelta
        | ToolCallStarted
        | ToolCallCompleted
        | SubAgentStarted
        | SubAgentCompleted
        | AgentStarted
        | FinalResponse
        | ApprovalRequired
        | ApprovalResolved
        | ErrorEvent
        | RawEvent
    ),
    Field(discriminator="type"),
]


_TOOL_ROLES = {"tool", "sub_tool"}

_APPROVAL_RESOLVED_TYPES = {
    "approval_pending",
    "approval_approved",
    "approval_denied",
    "approval_modified",
    "approval_timeout",
    "approval_bypassed",
    "approval_escalated",
}


def parse_event(payload: dict[str, Any]) -> Event:
    """Project a raw SSE wire payload into a semantic `Event`.

    Wire shape (from `framework/utils/sse.py::event_to_base_dict`):
        {type, call_id, parent_call_id, root_call_id, content, timestamp, seq, metadata}

    Anything we don't recognize falls through as `RawEvent`.
    """
    wire_type = payload.get("type")
    if not isinstance(wire_type, str):
        return _raw(payload, str(wire_type))

    base = _base_fields(payload)
    content = payload.get("content")
    metadata = payload.get("metadata") or {}

    if wire_type == "delta":
        if isinstance(content, str):
            if metadata.get("content_type") == "reasoning":
                summary_index = metadata.get("reasoning_summary_index")
                item_id = metadata.get("reasoning_item_id")
                return ReasoningDelta(
                    text=content,
                    reasoning_summary_index=summary_index if isinstance(summary_index, int) else None,
                    reasoning_item_id=item_id if isinstance(item_id, str) else None,
                    **base,
                )
            return TextDelta(text=content, **base)
        return _raw(payload, wire_type)

    if wire_type == "start":
        if not isinstance(content, dict):
            return _raw(payload, wire_type)
        role = content.get("role")
        name = content.get("name") or metadata.get("display_name") or ""
        input_ = content.get("input")
        if role in _TOOL_ROLES:
            arguments = input_ if isinstance(input_, dict) else _maybe_json(input_)
            return ToolCallStarted(name=name, arguments=arguments, **base)
        if role == "sub_agent":
            return SubAgentStarted(subagent=name, input=input_, **base)
        if role == "agent":
            return AgentStarted(agent=name, input=input_, **base)
        return _raw(payload, wire_type)

    if wire_type == "end":
        if not isinstance(content, dict):
            return _raw(payload, wire_type)
        result = content.get("result")
        duration = _coerce_duration_ms(content.get("duration"))
        metrics = {k: v for k, v in content.items() if k != "result"}
        # End events are emitted by every executable in the call chain. The root
        # run has no parent and is its own root call.
        root_call_id = base.get("root_call_id")
        is_root = base.get("parent_call_id") is None and (root_call_id is None or root_call_id == base["call_id"])
        if is_root:
            text = result if isinstance(result, str) else ""
            agent = metadata.get("display_name")
            reasoning_summary = content.get("reasoning_summary")
            return FinalResponse(
                agent=agent,
                text=text,
                result=result,
                reasoning_summary=reasoning_summary if isinstance(reasoning_summary, str) else None,
                metrics=metrics,
                **base,
            )
        name = metadata.get("display_name") or ""
        # Verbose runs emit nested end events; tool ends carry content_type=json + duration.
        if metadata.get("content_type") == "json" and "duration" in content:
            return ToolCallCompleted(name=name, result=result, duration_ms=duration, **base)
        return SubAgentCompleted(subagent=name, result=result, duration_ms=duration, **base)

    if wire_type == "error":
        message, code = _extract_error(content)
        return ErrorEvent(message=message, code=code, **base)

    if wire_type == "approval_required":
        if not isinstance(content, dict):
            return _raw(payload, wire_type)
        try:
            return ApprovalRequired(
                approval_id=str(content.get("id", "")),
                tool=str(content.get("tool_name", "")),
                arguments=content.get("arguments") or {},
                timeout=content.get("timeout"),
                conversation_id=content.get("conversation_id"),
                **base,
            )
        except ValidationError:
            # Pydantic v2 coerces None/int/float/numeric-string for `timeout`;
            # anything else (e.g. malformed object) falls through to RawEvent
            # so a buggy server can't crash the SSE stream.
            return _raw(payload, wire_type)

    if wire_type in _APPROVAL_RESOLVED_TYPES:
        decision = wire_type.removeprefix("approval_")
        approval_id = None
        reason = None
        if isinstance(content, dict):
            approval_id = content.get("id")
            reason = content.get("reason")
        return ApprovalResolved(
            approval_id=approval_id,
            decision=decision,  # type: ignore[arg-type]
            reason=reason,
            **base,
        )

    return _raw(payload, wire_type)


def _base_fields(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "call_id": str(payload.get("call_id", "")),
        "parent_call_id": payload.get("parent_call_id"),
        "root_call_id": payload.get("root_call_id"),
        "seq": payload.get("seq"),
        "timestamp": payload.get("timestamp"),
        "raw": payload,
    }


def _raw(payload: dict[str, Any], wire_type: str) -> RawEvent:
    return RawEvent(
        wire_type=wire_type,
        content=payload.get("content"),
        metadata=payload.get("metadata") or {},
        **_base_fields(payload),
    )


def _maybe_json(value: Any) -> Any:
    """Best-effort parse of stringified JSON tool arguments."""
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _coerce_duration_ms(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(float(value) * 1000)
    except (TypeError, ValueError):
        return None


def _extract_error(content: Any) -> tuple[str, str | None]:
    if isinstance(content, dict):
        return str(content.get("error_message") or content.get("message") or "Unknown error"), (
            content.get("error_type")
        )
    return str(content) if content else "Unknown error", None


__all__ = [
    "AgentStarted",
    "ApprovalRequired",
    "ApprovalResolved",
    "ErrorEvent",
    "Event",
    "FinalResponse",
    "RawEvent",
    "ReasoningDelta",
    "SubAgentCompleted",
    "SubAgentStarted",
    "TextDelta",
    "ToolCallCompleted",
    "ToolCallStarted",
    "parse_event",
]
