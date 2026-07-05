"""Goal-mode wait primitives backed by Workflow API execution."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from config.settings import GOAL_CONTINUATION_STALE_AFTER_SECONDS, GOAL_TIMED_CONTINUATION_STALE_GRACE_SECONDS
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.goals.models import GOAL_ACTIVE_STATUSES, SUMMARY_MAX_CHARS, GoalContinuationCreate
from framework.services.goal_service import GoalService
from framework.services.goal_workflow_primitives import (
    GoalWorkflowPrimitiveType,
    request_goal_workflow_primitive,
)
from tools.automation.event_guidance import EVENT_TRIGGER_GUIDANCE

DurationUnit = Literal["seconds", "minutes", "hours", "days"]
TimeoutDurationUnit = Literal["minutes", "hours", "days"]
WaitType = Literal["timer", "date", "property_change", "event"]

_MAX_ID_CHARS = 255
_MAX_WAIT_BRANCHES = 8
_MAX_DURATION_MS = 366 * 24 * 60 * 60 * 1000
_RFC3339_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")
_DURATION_UNIT_TO_MS = {
    "seconds": 1000,
    "minutes": 60_000,
    "hours": 3_600_000,
    "days": 86_400_000,
}

Purpose = Annotated[
    str,
    Field(
        min_length=1,
        max_length=SUMMARY_MAX_CHARS,
        description="User-visible reason the active goal is pausing, without workflow/node implementation details.",
    ),
]
PositiveDuration = Annotated[
    int,
    Field(ge=1, description="Positive duration value. Pair with duration_unit."),
]
WaitDurationValue = Annotated[
    int,
    Field(ge=1, description="Required only for timer waits. Positive duration value paired with duration_unit."),
]
WaitDurationUnit = Annotated[
    DurationUnit | None,
    Field(default=None, description="Required only for timer waits. One of seconds, minutes, hours, or days."),
]
TargetDateInput = Annotated[
    str | None,
    Field(
        default=None,
        min_length=1,
        description=(
            "Required only for date waits. Future RFC3339 datetime with timezone, for example "
            "2026-07-10T09:00:00-04:00."
        ),
    ),
]
ObjectType = Annotated[
    str | None,
    Field(
        default=None,
        max_length=_MAX_ID_CHARS,
        description="Required only for property_change waits. Exact object type for the watched object.",
    ),
]
ObjectId = Annotated[
    str | None,
    Field(
        default=None,
        max_length=_MAX_ID_CHARS,
        description="Required only for property_change waits. Exact object id for the watched object.",
    ),
]
EventSource = Annotated[
    str | None,
    Field(
        default=None,
        min_length=1,
        max_length=120,
        description=(
            f"Workflow event source for ingested signals. This is not a public webhook URL. {EVENT_TRIGGER_GUIDANCE}"
        ),
    ),
]
EventType = Annotated[
    str | None,
    Field(
        default=None,
        min_length=1,
        max_length=120,
        description=f"Workflow event type emitted by the source. {EVENT_TRIGGER_GUIDANCE}",
    ),
]
JsonObjectInput = Annotated[
    dict[str, Any] | None,
    Field(default=None, description="Optional JSON object with semantic context for the wait."),
]
PropertyFilterInput = Annotated[
    dict[str, Any] | None,
    Field(
        default=None,
        description=(
            "Required and non-empty only for property_change waits. Structured filter evaluated against the selected "
            "object."
        ),
    ),
]
EventFilterInput = Annotated[
    dict[str, Any] | None,
    Field(
        default=None,
        description=(
            "Required and non-empty only for event waits. Structured filter evaluated against ingested workflow event "
            "payloads."
        ),
    ),
]
TimeoutValue = Annotated[
    int,
    Field(
        ge=1, description="Optional only for property_change waits. Positive timeout value paired with timeout_unit."
    ),
]
TimeoutUnit = Annotated[
    TimeoutDurationUnit | None,
    Field(default=None, description="Optional only for property_change waits. One of minutes, hours, or days."),
]


class WaitBranchInput(BaseModel):
    """One semantic branch in a goal wait race.

    Mode requirements:
    - timer: duration_value and duration_unit.
    - date: target_date as a future RFC3339 datetime with timezone, for example 2026-07-10T09:00:00-04:00.
    - property_change: wait_for_any must also receive object_type and object_id, and the branch needs
      property_filter.
    - event: source, event_type, and event_filter. Use workflow event names exactly; examples include
      {"source":"slack","eventType":"message_posted"},
      {"source":"slack","eventType":"agent_mentioned"}, or {"source":"mail","eventType":"email_received"}.

    timeout_value and timeout_unit are not supported inside wait_for_any branches.
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$",
        description="Stable branch id such as reply_received or timeout.",
    )
    label: str | None = Field(default=None, min_length=1, max_length=120, description="Optional display label.")
    wait_type: WaitType = Field(
        description="Branch mode: timer, date, property_change, or event. Each mode has its own required fields."
    )
    duration_value: int | None = Field(
        default=None,
        ge=1,
        description="Required only when wait_type is timer. Positive duration value.",
    )
    duration_unit: DurationUnit | None = Field(
        default=None,
        description="Required only when wait_type is timer. One of seconds, minutes, hours, or days.",
    )
    target_date: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "Required only when wait_type is date. Future RFC3339 datetime with timezone, for example "
            "2026-07-10T09:00:00-04:00."
        ),
    )
    property_filter: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Required and non-empty only when wait_type is property_change. Structured filter evaluated against the "
            "selected object; wait_for_any must also receive top-level object_type and object_id."
        ),
    )
    source: EventSource = None
    event_type: EventType = None
    event_filter: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Required and non-empty only when wait_type is event. Structured filter evaluated against ingested "
            "workflow event payloads."
        ),
    )


WaitBranchList = Annotated[
    list[WaitBranchInput],
    Field(min_length=2, max_length=_MAX_WAIT_BRANCHES),
]


def _tool_error(tool_name: str, message: str) -> ToolError:
    return ToolError(message, tool_name=tool_name, is_retryable=False, error_type="VALIDATION_ERROR")


def _runtime_id(value: Any, field_name: str, tool_name: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise _tool_error(tool_name, f"{field_name} is required")
    return value


def _optional_exact_string(value: str | None, field_name: str, tool_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or value.strip() != value:
        raise _tool_error(tool_name, f"{field_name} must be a non-empty exact string")
    return value


def _json_object(value: dict[str, Any] | None, field_name: str, tool_name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise _tool_error(tool_name, f"{field_name} must be a JSON object")
    return dict(value)


def _non_empty_json_object(value: dict[str, Any] | None, field_name: str, tool_name: str) -> dict[str, Any]:
    payload = _json_object(value, field_name, tool_name)
    if not payload:
        raise _tool_error(tool_name, f"{field_name} must be a non-empty JSON object")
    return payload


async def _active_goal_context(kwargs: dict[str, Any], *, tool_name: str) -> tuple[str, str, str, Any]:
    conversation_id = _runtime_id(kwargs.get("conversation_id"), "conversation_id", tool_name)
    user_id = _runtime_id(kwargs.get("user_id"), "user_id", tool_name)
    call_id = _runtime_id(kwargs.get("call_id"), "call_id", tool_name)
    snapshot = await GoalService.get_active_goal(conversation_id)
    if snapshot is None:
        raise _tool_error(tool_name, f"{tool_name} requires an active goal in this conversation")
    if snapshot.goal.status not in GOAL_ACTIVE_STATUSES:
        raise _tool_error(tool_name, f"Cannot use {tool_name} while the active goal is {snapshot.goal.status!r}")
    return user_id, call_id, conversation_id, snapshot


def _idempotency_key(*, primitive: GoalWorkflowPrimitiveType, goal_id: str, call_id: str) -> str:
    digest = hashlib.sha256(f"{primitive}|{goal_id}|{call_id}".encode()).hexdigest()
    return f"goal_runtime:{primitive}:{digest[:32]}"


def _duration_ms(value: int, unit: DurationUnit, *, field_name: str, tool_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _tool_error(tool_name, f"{field_name} must be a positive integer")
    if unit not in _DURATION_UNIT_TO_MS:
        raise _tool_error(tool_name, f"{field_name}_unit must be one of seconds, minutes, hours, days")
    ms = value * _DURATION_UNIT_TO_MS[unit]
    if ms > _MAX_DURATION_MS:
        raise _tool_error(tool_name, f"{field_name} cannot exceed 366 days")
    return ms


def _duration_pair(
    value: int | None,
    unit: DurationUnit | None,
    *,
    field_name: str,
    tool_name: str,
) -> tuple[int, DurationUnit]:
    if value is None or unit is None:
        raise _tool_error(tool_name, f"{field_name} requires value and unit")
    _duration_ms(value, unit, field_name=field_name, tool_name=tool_name)
    return value, unit


def _timeout_duration_pair(
    value: int | None,
    unit: TimeoutDurationUnit | None,
    *,
    field_name: str,
    tool_name: str,
) -> tuple[int, TimeoutDurationUnit] | None:
    if value is None and unit is None:
        return None
    if value is None or unit is None:
        raise _tool_error(tool_name, f"{field_name} requires value and unit")
    _duration_ms(value, unit, field_name=field_name, tool_name=tool_name)
    return value, unit


def _future_rfc3339_datetime(value: str | None, field_name: str, tool_name: str) -> str:
    exact = _optional_exact_string(value, field_name, tool_name)
    if exact is None:
        raise _tool_error(tool_name, f"{field_name} is required for date waits")
    if not _RFC3339_DATETIME_RE.match(exact):
        raise _tool_error(tool_name, f"{field_name} must be an RFC3339 datetime with timezone")
    parse_value = f"{exact[:-1]}+00:00" if exact.endswith("Z") else exact
    try:
        parsed = datetime.fromisoformat(parse_value)
    except ValueError as exc:
        raise _tool_error(tool_name, f"{field_name} must be an RFC3339 datetime with timezone") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise _tool_error(tool_name, f"{field_name} must include a timezone")
    if parsed.astimezone(timezone.utc) <= datetime.now(timezone.utc):
        raise _tool_error(tool_name, f"{field_name} must be in the future")
    return exact


def _object_context(
    object_type: str | None,
    object_id: str | None,
    *,
    required: bool,
    tool_name: str,
) -> tuple[str | None, str | None]:
    exact_type = _optional_exact_string(object_type, "object_type", tool_name)
    exact_id = _optional_exact_string(object_id, "object_id", tool_name)
    if not required and (exact_type is not None or exact_id is not None):
        raise _tool_error(tool_name, "object_type and object_id are only supported for property_change waits")
    if required and (exact_type is None or exact_id is None):
        raise _tool_error(tool_name, "object_type and object_id are required for this wait")
    if exact_id is not None and exact_type is None:
        raise _tool_error(tool_name, "object_type is required when object_id is provided")
    return exact_type, exact_id


def _base_metadata(
    metadata: dict[str, Any] | None,
    *,
    primitive: GoalWorkflowPrimitiveType,
    conversation_id: str,
    object_type: str | None,
    object_id: str | None,
    tool_name: str,
) -> dict[str, Any]:
    payload = _json_object(metadata, "metadata", tool_name)
    payload["primitive"] = primitive
    payload["conversationId"] = conversation_id
    if object_type is not None:
        payload["objectType"] = object_type
    if object_id is not None:
        payload["objectId"] = object_id
    return payload


def _continuation_payload(
    *,
    goal_id: str,
    primitive: GoalWorkflowPrimitiveType,
    purpose: str,
    call_id: str,
    metadata: dict[str, Any],
    expected_event: dict[str, Any] | None = None,
    expected_fire_at: datetime | None = None,
    health_check_at: datetime | None = None,
) -> GoalContinuationCreate:
    return GoalContinuationCreate(
        goal_id=goal_id,
        summary=purpose,
        wait_kind=primitive,
        expected_fire_at=expected_fire_at,
        health_check_at=health_check_at,
        expected_event=expected_event or {},
        idempotency_key=_idempotency_key(primitive=primitive, goal_id=goal_id, call_id=call_id),
        metadata=metadata,
    )


def _now_utc_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _datetime_from_rfc3339(value: str) -> datetime:
    parse_value = f"{value[:-1]}+00:00" if value.endswith("Z") else value
    return datetime.fromisoformat(parse_value).astimezone(timezone.utc).replace(tzinfo=None)


def _fire_at_for_wait_config(config: dict[str, Any]) -> datetime | None:
    wait_type = config.get("waitType")
    if wait_type == "timer":
        return _now_utc_naive() + timedelta(
            milliseconds=_duration_ms(
                config["durationValue"],
                config["durationUnit"],
                field_name="duration",
                tool_name="wait",
            )
        )
    if wait_type == "date":
        return _datetime_from_rfc3339(config["targetDate"])
    if config.get("hasTimeout") is True:
        return _now_utc_naive() + timedelta(
            milliseconds=_duration_ms(
                config["timeoutValue"],
                config["timeoutUnit"],
                field_name="timeout",
                tool_name="wait",
            )
        )
    return None


def _expected_fire_at_for_primitive(
    primitive: GoalWorkflowPrimitiveType,
    config: dict[str, Any],
) -> datetime | None:
    if primitive == "delay":
        return _now_utc_naive() + timedelta(milliseconds=int(config["durationMs"]))
    if primitive == "wait_until":
        return _fire_at_for_wait_config(config)
    if primitive == "wait_for_any":
        candidates = [
            value
            for value in (_fire_at_for_wait_config(branch) for branch in config.get("branches", []))
            if value is not None
        ]
        return min(candidates) if candidates else None
    return None


def _health_check_at(expected_fire_at: datetime | None) -> datetime:
    if expected_fire_at is not None:
        return expected_fire_at + timedelta(seconds=GOAL_TIMED_CONTINUATION_STALE_GRACE_SECONDS)
    return _now_utc_naive() + timedelta(seconds=GOAL_CONTINUATION_STALE_AFTER_SECONDS)


def _tool_response(result: Any, *, primitive: GoalWorkflowPrimitiveType) -> dict[str, Any]:
    continuation = result.continuation
    return {
        "status": "waiting",
        "primitive": primitive,
        "goal_id": continuation.goal_id,
        "goal_version": result.snapshot.goal.version,
        "wait_summary": continuation.summary,
    }


def _wait_config(
    *,
    wait_type: WaitType,
    duration_value: int | None,
    duration_unit: DurationUnit | None,
    target_date: str | None,
    property_filter: dict[str, Any] | None,
    source: str | None,
    event_type: str | None,
    event_filter: dict[str, Any] | None,
    timeout_value: int | None,
    timeout_unit: TimeoutDurationUnit | None,
    tool_name: str,
) -> dict[str, Any]:
    config: dict[str, Any] = {"waitType": wait_type}
    if wait_type == "timer":
        value, unit = _duration_pair(duration_value, duration_unit, field_name="duration", tool_name=tool_name)
        config.update({"durationValue": value, "durationUnit": unit})
    elif wait_type == "date":
        config["targetDate"] = _future_rfc3339_datetime(target_date, "target_date", tool_name)
    elif wait_type == "property_change":
        config["propertyFilter"] = _non_empty_json_object(property_filter, "property_filter", tool_name)
        timeout_pair = _timeout_duration_pair(timeout_value, timeout_unit, field_name="timeout", tool_name=tool_name)
        if timeout_pair is not None:
            config["hasTimeout"] = True
            config["timeoutValue"], config["timeoutUnit"] = timeout_pair
    elif wait_type == "event":
        exact_source = _optional_exact_string(source, "source", tool_name)
        exact_event_type = _optional_exact_string(event_type, "event_type", tool_name)
        if exact_source is None or exact_event_type is None:
            raise _tool_error(tool_name, "source and event_type are required for event waits")
        config["source"] = exact_source
        config["eventType"] = exact_event_type
        config["eventFilter"] = _non_empty_json_object(event_filter, "event_filter", tool_name)
    else:
        raise _tool_error(tool_name, "wait_type must be one of timer, date, property_change, event")
    return config


def _branch_config(branch: WaitBranchInput, *, index: int, tool_name: str) -> dict[str, Any]:
    config = _wait_config(
        wait_type=branch.wait_type,
        duration_value=branch.duration_value,
        duration_unit=branch.duration_unit,
        target_date=branch.target_date,
        property_filter=branch.property_filter,
        source=branch.source,
        event_type=branch.event_type,
        event_filter=branch.event_filter,
        timeout_value=None,
        timeout_unit=None,
        tool_name=f"{tool_name} branch {index}",
    )
    config["id"] = branch.id
    config["label"] = branch.label or branch.id
    return config


async def _request_primitive(
    *,
    primitive: GoalWorkflowPrimitiveType,
    tool_name: str,
    purpose: str,
    config: dict[str, Any],
    user_id: str,
    call_id: str,
    conversation_id: str,
    snapshot: Any,
    object_type: str | None,
    object_id: str | None,
    metadata: dict[str, Any] | None,
    expected_event: dict[str, Any] | None = None,
) -> dict[str, Any]:
    expected_fire_at = _expected_fire_at_for_primitive(primitive, config)
    health_check_at = _health_check_at(expected_fire_at)
    metadata_payload = _base_metadata(
        metadata,
        primitive=primitive,
        conversation_id=conversation_id,
        object_type=object_type,
        object_id=object_id,
        tool_name=tool_name,
    )
    if expected_fire_at is not None:
        metadata_payload["expectedFireAt"] = expected_fire_at.isoformat()
    metadata_payload["healthCheckAt"] = health_check_at.isoformat()
    payload = _continuation_payload(
        goal_id=snapshot.goal.id,
        primitive=primitive,
        purpose=purpose,
        call_id=call_id,
        metadata=metadata_payload,
        expected_event=expected_event,
        expected_fire_at=expected_fire_at,
        health_check_at=health_check_at,
    )
    result = await request_goal_workflow_primitive(
        payload,
        primitive=primitive,
        config=config,
        user_id=user_id,
        object_type=object_type,
        object_id=object_id,
    )
    return _tool_response(result, primitive=primitive)


@tool(
    name="delay",
    agent=["MainAgent"],
    label="Delay Goal",
    description=(
        "Pause the active goal and resume it after a fixed duration. Requires an active goal; for a plain "
        "conversation pause use sleep."
    ),
    tags=["goal", "wait", "delay"],
    group="Goals",
    icon="clock",
    runtime_visibility="goal_mode",
    progress_updates=(("goal_wait_queued", "Setting the goal to wait..."),),
)
async def delay(
    purpose: Purpose,
    duration_value: PositiveDuration,
    duration_unit: DurationUnit,
    metadata: JsonObjectInput = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Pause the active goal for a fixed duration.

    Requires an active goal; for a plain conversation pause use sleep.

    Args:
        purpose: User-visible reason the active goal is pausing.
        duration_value: Positive duration value.
        duration_unit: Duration unit: seconds, minutes, hours, or days.
        metadata: Optional JSON object with semantic context for the wait.
    """
    tool_name = "delay"
    user_id, call_id, conversation_id, snapshot = await _active_goal_context(kwargs, tool_name=tool_name)
    duration_ms = _duration_ms(duration_value, duration_unit, field_name="duration", tool_name=tool_name)
    return await _request_primitive(
        primitive="delay",
        tool_name=tool_name,
        purpose=purpose,
        config={"durationMs": duration_ms},
        user_id=user_id,
        call_id=call_id,
        conversation_id=conversation_id,
        snapshot=snapshot,
        object_type=None,
        object_id=None,
        metadata=metadata,
    )


@tool(
    name="wait_until",
    agent=["MainAgent"],
    label="Wait Until",
    description=(
        "Pause the active goal until one timer, date, object-property, or workflow event signal is satisfied."
    ),
    tags=["goal", "wait", "event"],
    group="Goals",
    icon="agentic-playbook",
    runtime_visibility="goal_mode",
    progress_updates=(("goal_wait_queued", "Setting the goal to wait..."),),
)
async def wait_until(
    purpose: Purpose,
    wait_type: WaitType,
    duration_value: WaitDurationValue | None = None,
    duration_unit: WaitDurationUnit = None,
    target_date: TargetDateInput = None,
    property_filter: PropertyFilterInput = None,
    source: EventSource = None,
    event_type: EventType = None,
    event_filter: EventFilterInput = None,
    object_type: ObjectType = None,
    object_id: ObjectId = None,
    timeout_value: TimeoutValue | None = None,
    timeout_unit: TimeoutUnit = None,
    metadata: JsonObjectInput = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Wait for one semantic condition or ingested event signal, then resume the active goal.

    Per-mode requirements:
    | wait_type | Required fields | Notes |
    | --- | --- | --- |
    | timer | duration_value, duration_unit | Fixed goal wait; duration_unit is seconds, minutes, hours, or days. |
    | date | target_date | Future RFC3339 datetime with timezone; date-only values are invalid. |
    | property_change | object_type, object_id, property_filter | Only this mode accepts timeout_value/unit. |
    | event | source, event_type, event_filter | Use exact workflow event names and non-empty event_filter. |

    Event guidance: For EVENT triggers, event_config must use workflow event names exactly, for example
    {"source":"slack","eventType":"message_posted"} for Slack messages,
    {"source":"slack","eventType":"agent_mentioned"} for Slack app mentions, or
    {"source":"mail","eventType":"email_received"} for received email.

    Examples:
        Timer: wait_type="timer", duration_value=2, duration_unit="hours".
        Date: wait_type="date", target_date="2026-07-10T09:00:00-04:00".
        Property change: wait_type="property_change", object_type="meeting", object_id="meeting_1",
            property_filter={"filters":[{"field":"status","operator":"equals","value":"accepted"}]}.
        Event: wait_type="event", source="mail", event_type="email_received",
            event_filter={"filters":[{"field":"from","operator":"equals","value":"justin@example.com"}]}.

    Args:
        purpose: User-visible reason the active goal is pausing.
        wait_type: Mutually exclusive wait mode: timer, date, property_change, or event.
        duration_value: Required only for timer waits. Positive duration value paired with duration_unit.
        duration_unit: Required only for timer waits. One of seconds, minutes, hours, or days.
        target_date: Required only for date waits. Future RFC3339 datetime with timezone, for example
            2026-07-10T09:00:00-04:00.
        property_filter: Required and non-empty only for property_change waits. Structured filter evaluated against
            the selected object.
        source: Required only for event waits. Workflow event source, for example slack or mail; this is not a
            public webhook URL.
        event_type: Required only for event waits. Workflow event type emitted by the source, for example
            message_posted, agent_mentioned, or email_received.
        event_filter: Required and non-empty only for event waits. Structured filter evaluated against ingested
            workflow event payloads.
        object_type: Required only for property_change waits. Exact object type for the watched object.
        object_id: Required only for property_change waits. Exact object id for the watched object.
        timeout_value: Optional only for property_change waits. Positive timeout value paired with timeout_unit.
        timeout_unit: Optional only for property_change waits. One of minutes, hours, or days.
        metadata: Optional JSON object with semantic context for the wait.
    """
    tool_name = "wait_until"
    user_id, call_id, conversation_id, snapshot = await _active_goal_context(kwargs, tool_name=tool_name)
    exact_object_type, exact_object_id = _object_context(
        object_type,
        object_id,
        required=wait_type == "property_change",
        tool_name=tool_name,
    )
    config = _wait_config(
        wait_type=wait_type,
        duration_value=duration_value,
        duration_unit=duration_unit,
        target_date=target_date,
        property_filter=property_filter,
        source=source,
        event_type=event_type,
        event_filter=event_filter,
        timeout_value=timeout_value,
        timeout_unit=timeout_unit,
        tool_name=tool_name,
    )
    expected_event = (
        {"waitType": "event", "source": config["source"], "eventType": config["eventType"]}
        if wait_type == "event"
        else {"waitType": wait_type}
    )
    return await _request_primitive(
        primitive="wait_until",
        tool_name=tool_name,
        purpose=purpose,
        config=config,
        user_id=user_id,
        call_id=call_id,
        conversation_id=conversation_id,
        snapshot=snapshot,
        object_type=exact_object_type,
        object_id=exact_object_id,
        metadata=metadata,
        expected_event=expected_event,
    )


@tool(
    name="wait_for_any",
    agent=["MainAgent"],
    label="Wait For Any",
    description=(
        "Pause the active goal until the first of several timer, date, property, or workflow event branches wins."
    ),
    tags=["goal", "wait", "race"],
    group="Goals",
    icon="agentic-playbook",
    runtime_visibility="goal_mode",
    progress_updates=(("goal_wait_queued", "Setting the goal to wait..."),),
)
async def wait_for_any(
    purpose: Purpose,
    branches: WaitBranchList,
    object_type: ObjectType = None,
    object_id: ObjectId = None,
    metadata: JsonObjectInput = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Wait for whichever branch happens first, then resume the active goal."""
    tool_name = "wait_for_any"
    user_id, call_id, conversation_id, snapshot = await _active_goal_context(kwargs, tool_name=tool_name)
    requires_object = any(branch.wait_type == "property_change" for branch in branches)
    exact_object_type, exact_object_id = _object_context(
        object_type,
        object_id,
        required=requires_object,
        tool_name=tool_name,
    )
    branch_configs = [_branch_config(branch, index=index, tool_name=tool_name) for index, branch in enumerate(branches)]
    if len({branch["id"] for branch in branch_configs}) != len(branch_configs):
        raise _tool_error(tool_name, "branch ids must be unique")
    expected_event = {
        "waitType": "race",
        "branches": [{"id": branch["id"], "waitType": branch["waitType"]} for branch in branch_configs],
    }
    return await _request_primitive(
        primitive="wait_for_any",
        tool_name=tool_name,
        purpose=purpose,
        config={"branches": branch_configs},
        user_id=user_id,
        call_id=call_id,
        conversation_id=conversation_id,
        snapshot=snapshot,
        object_type=exact_object_type,
        object_id=exact_object_id,
        metadata=metadata,
        expected_event=expected_event,
    )
