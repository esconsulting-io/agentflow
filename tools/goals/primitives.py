"""Goal-mode wait primitives backed by Workflow API execution."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from config.settings import (
    GOAL_CONTINUATION_STALE_AFTER_SECONDS,
    GOAL_DEFAULT_WAIT_CHECK_IN_SECONDS,
    GOAL_TIMED_CONTINUATION_STALE_GRACE_SECONDS,
)
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.goals.models import GOAL_ACTIVE_STATUSES, SUMMARY_MAX_CHARS, GoalContinuationCreate
from framework.services.goal_service import GoalService
from framework.services.goal_workflow_primitives import (
    GoalWorkflowPrimitiveType,
    request_goal_workflow_primitive,
)
from framework.utils.datetime_utils import utc_now_naive
from framework.utils.graphql_helper import execute_graphql

DurationUnit = Literal["seconds", "minutes", "hours", "days"]
WaitType = Literal["timer", "date", "event"]

_MAX_WAIT_BRANCHES = 8
_MAX_WAIT_BRANCHES_WITH_CHECK_IN = _MAX_WAIT_BRANCHES + 1
_MAX_DURATION_MS = 366 * 24 * 60 * 60 * 1000
_WAIT_SIGNATURE_METADATA_KEY = "waitSignature"
_RFC3339_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")
_DURATION_UNIT_TO_MS = {
    "seconds": 1000,
    "minutes": 60_000,
    "hours": 3_600_000,
    "days": 86_400_000,
}
GOAL_WAIT_EVENT_CATALOG_QUERY = """
query GoalWaitEventCatalog {
  journeyEventCatalog {
    sources {
      id
      label
      events {
        source
        eventType
        label
        description
        supportedSurfaces
        objectTypes
        waitFilterFields
        defaultWaitFilter
      }
    }
  }
}
"""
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
WaitTypeInput = Annotated[
    WaitType,
    Field(description="Wait mode: timer, date, or event. Each mode has its own required fields."),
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
EventId = Annotated[
    str | None,
    Field(
        default=None,
        min_length=3,
        max_length=241,
        description=(
            "Exact catalog event_id copied from list_goal_wait_events, such as calendar.event_updated or "
            "slack.message_posted. Use this single field for event waits; do not split it into source/event_type."
        ),
    ),
]
JsonObjectInput = Annotated[
    dict[str, Any] | None,
    Field(default=None, description="Optional JSON object with semantic context for the wait."),
]
EventFilterInput = Annotated[
    dict[str, Any] | None,
    Field(
        default=None,
        description=(
            "Required and non-empty only for event waits. Structured filter evaluated against ingested workflow event "
            "payloads. Use list_goal_wait_events for available fields and default filters."
        ),
    ),
]
CheckInAfterSeconds = Annotated[
    int | None,
    Field(
        default=None,
        ge=1,
        description=(
            "Optional seconds before the automatic reassessment branch fires for external waits. "
            "Defaults to the tenant goal check-in setting. Do not pass this when any wait_for_any branch is a "
            "timer/date branch."
        ),
    ),
]
CatalogEventId = Annotated[
    str | None,
    Field(
        default=None,
        min_length=3,
        max_length=241,
        description="Optional exact catalog event_id to return, such as mail.email_received.",
    ),
]


class WaitBranchInput(BaseModel):
    """One semantic branch in a goal wait race.

    Mode requirements:
    - timer: duration_value and duration_unit.
    - date: target_date as a future RFC3339 datetime with timezone, for example 2026-07-10T09:00:00-04:00.
    - event: event_id and event_filter from list_goal_wait_events.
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
        description="Branch mode: timer, date, or event. Each mode has its own required fields."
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
    event_id: EventId = None
    event_filter: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Required and non-empty only when wait_type is event. Structured filter evaluated against ingested "
            "workflow event payloads. Use list_goal_wait_events for available fields and default filters."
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


def _event_id_pair(value: str | None, *, field_name: str, tool_name: str, required: bool) -> tuple[str, str] | None:
    exact = _optional_exact_string(value, field_name, tool_name)
    if exact is None:
        if required:
            raise _tool_error(tool_name, f"{field_name} is required for event waits")
        return None
    parts = exact.split(".")
    if len(parts) != 2 or any(not part or part == "*" for part in parts):
        raise _tool_error(
            tool_name,
            f"{field_name} must be an exact catalog event id like calendar.event_updated",
        )
    return parts[0], parts[1]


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


def _has_filter_rule(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    filters = value.get("filters")
    if isinstance(filters, list):
        for item in filters:
            if not isinstance(item, dict):
                continue
            if (
                isinstance(item.get("field"), str)
                and item["field"]
                and isinstance(item.get("operator"), str)
                and item["operator"]
            ):
                return True
            if _has_filter_rule(item):
                return True
    groups = value.get("filterGroups")
    if isinstance(groups, list):
        return any(_has_filter_rule(item) for item in groups)
    return False


def _event_filter(value: dict[str, Any] | None, field_name: str, tool_name: str) -> dict[str, Any]:
    payload = _non_empty_json_object(value, field_name, tool_name)
    if not _has_filter_rule(payload):
        raise _tool_error(
            tool_name,
            f"{field_name} must use the catalog filter shape with filters/filterGroups and at least one rule",
        )
    return payload


def _filter_rule_fields(value: Any) -> set[str]:
    if not isinstance(value, dict):
        return set()
    fields: set[str] = set()
    filters = value.get("filters")
    if isinstance(filters, list):
        for item in filters:
            if not isinstance(item, dict):
                continue
            field = item.get("field")
            if isinstance(field, str) and field:
                fields.add(field)
            fields.update(_filter_rule_fields(item))
    groups = value.get("filterGroups")
    if isinstance(groups, list):
        for item in groups:
            fields.update(_filter_rule_fields(item))
    return fields


def _reject_removed_wait_args(kwargs: dict[str, Any], *, tool_name: str) -> None:
    removed = sorted(
        key for key in ("object_type", "object_id", "property_filter", "timeout_value", "timeout_unit") if key in kwargs
    )
    if removed:
        raise _tool_error(
            tool_name,
            f"{', '.join(removed)} are not supported for goal waits. Use list_goal_wait_events and event_filter "
            "fields from the catalog for field, status, object, email, calendar, Slack, and other external changes.",
        )
    split_event_args = sorted(key for key in ("source", "event_type") if key in kwargs)
    if split_event_args:
        raise _tool_error(
            tool_name,
            f"{', '.join(split_event_args)} are not supported for goal waits. Use event_id exactly as returned by "
            "list_goal_wait_events, for example calendar.event_updated.",
        )


def _wait_branch_input(value: WaitBranchInput | dict[str, Any], *, index: int, tool_name: str) -> WaitBranchInput:
    if isinstance(value, WaitBranchInput):
        return value
    try:
        return WaitBranchInput.model_validate(value)
    except ValidationError as exc:
        raise _tool_error(tool_name, f"branch {index} is invalid: {exc.errors()[0]['msg']}") from exc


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


async def _wait_event_catalog(
    tool_name: str,
    *,
    event_id: str | None = None,
) -> dict[str, Any]:
    exact_event_id = _optional_exact_string(event_id, "event_id", tool_name)
    if exact_event_id is not None:
        _event_id_pair(exact_event_id, field_name="event_id", tool_name=tool_name, required=True)
    response = await execute_graphql(
        "GoalWaitEventCatalog",
        GOAL_WAIT_EVENT_CATALOG_QUERY,
        tool_name=tool_name,
        prefer_internal_auth=True,
    )
    return _wait_event_catalog_response(response, event_id_filter=exact_event_id)


def _catalog_event_field_lookup(catalog: dict[str, Any]) -> dict[tuple[str, str], dict[str, dict[str, Any]]]:
    lookup: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    for source in catalog["sources"]:
        for event in source["events"]:
            fields = {
                field["id"]: field
                for field in event["wait_filter_fields"]
                if isinstance(field, dict) and isinstance(field.get("id"), str) and field["id"]
            }
            lookup[(event["source"], event["event_type"])] = fields
    return lookup


def _event_wait_configs(config: dict[str, Any]) -> list[dict[str, Any]]:
    configs: list[dict[str, Any]] = []
    if config.get("waitType") == "event":
        configs.append(config)
    branches = config.get("branches")
    if isinstance(branches, list):
        for branch in branches:
            if isinstance(branch, dict):
                configs.extend(_event_wait_configs(branch))
    return configs


def _filter_rule_entries(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, dict):
        return []
    entries: list[dict[str, Any]] = []
    filters = value.get("filters")
    if isinstance(filters, list):
        for item in filters:
            if not isinstance(item, dict):
                continue
            if (
                isinstance(item.get("field"), str)
                and item["field"]
                and isinstance(item.get("operator"), str)
                and item["operator"]
            ):
                entries.append(item)
            entries.extend(_filter_rule_entries(item))
    groups = value.get("filterGroups")
    if isinstance(groups, list):
        for item in groups:
            entries.extend(_filter_rule_entries(item))
    return entries


def _catalog_allowed_values(field: dict[str, Any], *, source: str, event_type: str, tool_name: str) -> set[str] | None:
    raw_values = field.get("allowedValues")
    if raw_values is None:
        return None
    if (
        not isinstance(raw_values, list)
        or not raw_values
        or any(not isinstance(item, str) or not item or item.strip() != item for item in raw_values)
    ):
        raise ToolError(
            f"journeyEventCatalog returned invalid allowedValues for {source}.{event_type}.{field['id']}",
            tool_name=tool_name,
            is_retryable=False,
            error_type="GOAL_WAIT_EVENT_CATALOG_INVALID",
        )
    return set(raw_values)


def _rule_values(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    return [value]


async def _validate_event_wait_fields(config: dict[str, Any], *, tool_name: str) -> None:
    event_waits = _event_wait_configs(config)
    if not event_waits:
        return
    catalog = await _wait_event_catalog(tool_name)
    lookup = _catalog_event_field_lookup(catalog)
    for event_wait in event_waits:
        source = event_wait["source"]
        event_type = event_wait["eventType"]
        allowed_field_defs = lookup.get((source, event_type))
        if allowed_field_defs is None:
            raise _tool_error(
                tool_name,
                f"{source}.{event_type} is not in the goal wait event catalog; call list_goal_wait_events",
            )
        used_fields = _filter_rule_fields(event_wait["eventFilter"])
        invalid_fields = sorted(used_fields - set(allowed_field_defs))
        if invalid_fields:
            raise _tool_error(
                tool_name,
                f"event_filter uses unsupported field(s) for {source}.{event_type}: "
                f"{', '.join(invalid_fields)}. Use only wait_filter_fields: "
                f"{', '.join(sorted(allowed_field_defs))}",
            )
        for rule in _filter_rule_entries(event_wait["eventFilter"]):
            field = rule["field"]
            allowed_values = _catalog_allowed_values(
                allowed_field_defs[field],
                source=source,
                event_type=event_type,
                tool_name=tool_name,
            )
            if allowed_values is None or "value" not in rule:
                continue
            invalid_values = [value for value in _rule_values(rule["value"]) if value not in allowed_values]
            if invalid_values:
                rendered_allowed = ", ".join(sorted(allowed_values))
                rendered_invalid = ", ".join(repr(value) for value in invalid_values)
                raise _tool_error(
                    tool_name,
                    f"event_filter value for {source}.{event_type}.{field} must be one of "
                    f"{rendered_allowed}; got {rendered_invalid}",
                )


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


def _base_metadata(
    metadata: dict[str, Any] | None,
    *,
    primitive: str,
    conversation_id: str,
    tool_name: str,
) -> dict[str, Any]:
    payload = _json_object(metadata, "metadata", tool_name)
    payload["primitive"] = primitive
    payload["conversationId"] = conversation_id
    return payload


async def _reject_duplicate_active_wait(
    *,
    goal_id: str,
    signature: dict[str, Any],
    tool_name: str,
) -> None:
    continuations = await GoalService.list_continuations(goal_id, limit=20)
    for continuation in continuations:
        if continuation.status != "active":
            continue
        if continuation.extra_metadata.get(_WAIT_SIGNATURE_METADATA_KEY) == signature:
            raise _tool_error(
                tool_name,
                "An active continuation already owns this wait; do not schedule a duplicate wait for the same "
                "external condition.",
            )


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


def _datetime_from_rfc3339(value: str) -> datetime:
    parse_value = f"{value[:-1]}+00:00" if value.endswith("Z") else value
    return datetime.fromisoformat(parse_value).astimezone(timezone.utc).replace(tzinfo=None)


def _fire_at_for_wait_config(config: dict[str, Any]) -> datetime | None:
    wait_type = config.get("waitType")
    if wait_type == "timer":
        return utc_now_naive() + timedelta(
            milliseconds=_duration_ms(
                config["durationValue"],
                config["durationUnit"],
                field_name="duration",
                tool_name="wait",
            )
        )
    if wait_type == "date":
        return _datetime_from_rfc3339(config["targetDate"])
    return None


def _expected_fire_at_for_primitive(
    primitive: GoalWorkflowPrimitiveType,
    config: dict[str, Any],
) -> datetime | None:
    if primitive == "delay":
        return utc_now_naive() + timedelta(milliseconds=int(config["durationMs"]))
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
    return utc_now_naive() + timedelta(seconds=GOAL_CONTINUATION_STALE_AFTER_SECONDS)


def _tool_response(
    result: Any,
    *,
    primitive: GoalWorkflowPrimitiveType,
    notices: list[str] | None = None,
) -> dict[str, Any]:
    continuation = result.continuation
    response = {
        "status": "waiting",
        "primitive": primitive,
        "goal_id": continuation.goal_id,
        "goal_version": result.snapshot.goal.version,
        "wait_summary": continuation.summary,
    }
    if notices:
        response["notices"] = notices
    return response


def _exact_catalog_string(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ToolError(
            f"journeyEventCatalog returned invalid {field_name}",
            tool_name="list_goal_wait_events",
            is_retryable=False,
            error_type="GOAL_WAIT_EVENT_CATALOG_INVALID",
        )
    return value


def _required_catalog_list(value: Any, field_name: str) -> list[Any]:
    if not isinstance(value, list):
        raise ToolError(
            f"journeyEventCatalog returned invalid {field_name}",
            tool_name="list_goal_wait_events",
            is_retryable=False,
            error_type="GOAL_WAIT_EVENT_CATALOG_INVALID",
        )
    return value


def _wait_event_catalog_response(
    response: dict[str, Any],
    *,
    event_id_filter: str | None = None,
) -> dict[str, Any]:
    catalog = response.get("journeyEventCatalog") if isinstance(response, dict) else None
    if not isinstance(catalog, dict):
        raise ToolError(
            "journeyEventCatalog response missing catalog",
            tool_name="list_goal_wait_events",
            is_retryable=False,
            error_type="GOAL_WAIT_EVENT_CATALOG_INVALID",
        )

    sources: list[dict[str, Any]] = []
    event_ids: list[str] = []
    matched_events: list[dict[str, Any]] = []
    for raw_source in _required_catalog_list(catalog.get("sources"), "sources"):
        if not isinstance(raw_source, dict):
            raise ToolError(
                "journeyEventCatalog returned invalid source",
                tool_name="list_goal_wait_events",
                is_retryable=False,
                error_type="GOAL_WAIT_EVENT_CATALOG_INVALID",
            )
        source_id = _exact_catalog_string(raw_source.get("id"), "source.id")
        source_events: list[dict[str, Any]] = []
        for raw_event in _required_catalog_list(raw_source.get("events"), f"{source_id}.events"):
            if not isinstance(raw_event, dict):
                raise ToolError(
                    "journeyEventCatalog returned invalid event",
                    tool_name="list_goal_wait_events",
                    is_retryable=False,
                    error_type="GOAL_WAIT_EVENT_CATALOG_INVALID",
                )
            supported_surfaces = _required_catalog_list(
                raw_event.get("supportedSurfaces"),
                f"{source_id}.supportedSurfaces",
            )
            if "wait_until" not in supported_surfaces and "wait_for_any" not in supported_surfaces:
                continue
            event_source = _exact_catalog_string(raw_event.get("source"), "event.source")
            event_type = _exact_catalog_string(raw_event.get("eventType"), "event.eventType")
            event_id = f"{event_source}.{event_type}"
            event_ids.append(event_id)
            if event_id_filter is not None and event_id != event_id_filter:
                continue
            event_payload = {
                "event_id": event_id,
                "source": event_source,
                "event_type": event_type,
                "label": _exact_catalog_string(raw_event.get("label"), "event.label"),
                "description": _exact_catalog_string(raw_event.get("description"), "event.description"),
                "object_types": _required_catalog_list(raw_event.get("objectTypes"), "event.objectTypes"),
                "wait_filter_fields": _required_catalog_list(
                    raw_event.get("waitFilterFields"),
                    "event.waitFilterFields",
                ),
                "default_wait_filter": raw_event.get("defaultWaitFilter"),
                "event_filter_shape": {
                    "filters": [{"field": "<wait_filter_fields.id>", "operator": "eq", "value": "<value>"}]
                },
            }
            matched_events.append(event_payload)
            source_events.append(event_payload)
        if source_events:
            sources.append(
                {
                    "source": source_id,
                    "label": _exact_catalog_string(raw_source.get("label"), "source.label"),
                    "events": source_events,
                }
            )

    result: dict[str, Any] = {
        "result": "ok",
        "event_ids": event_ids,
        "event_filter_contract": (
            "event_filter must be a JSON object with filters or filterGroups and at least one rule: "
            '{"field": "<wait_filter_fields.id>", "operator": "eq", "value": "<value>"}. '
            "Copy event_id and wait_filter_fields.id exactly; do not split event_id into source/event_type and do "
            "not translate labels into aliases such as meeting_id or snake_case variants. Use default_wait_filter "
            "when it applies; otherwise fill this shape from wait_filter_fields."
        ),
        "sources": sources,
    }
    if event_id_filter is not None:
        result["filtered_by"] = {"event_id": event_id_filter}
        if not matched_events:
            raise ToolError(
                f"No goal wait event matches {event_id_filter}; valid event_ids: {', '.join(event_ids)}",
                tool_name="list_goal_wait_events",
                is_retryable=False,
                error_type="GOAL_WAIT_EVENT_NOT_FOUND",
            )
        if len(matched_events) == 1:
            result["event"] = matched_events[0]
        else:
            result["events"] = matched_events
    return result


@tool(
    name="list_goal_wait_events",
    agent=["MainAgent"],
    label="List Goal Wait Events",
    description=(
        "Fetch the API-owned catalog of workflow event_ids, wait filter fields, and default filters available for "
        "goal event waits. Pass event_id for a compact lookup, such as event_id=mail.email_received. Do not pass "
        "separate source or event_type fields."
    ),
    tags=["goal", "wait", "event"],
    group="Goals",
    icon="agentic-playbook",
)
async def list_goal_wait_events(
    event_id: CatalogEventId = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Fetch the API-owned wait event catalog so goal waits use stable event_ids."""
    tool_name = "list_goal_wait_events"
    _reject_removed_wait_args(kwargs, tool_name=tool_name)
    return await _wait_event_catalog(tool_name, event_id=event_id)


def _wait_config(
    *,
    wait_type: WaitType,
    duration_value: int | None,
    duration_unit: DurationUnit | None,
    target_date: str | None,
    event_id: str | None,
    event_filter: dict[str, Any] | None,
    tool_name: str,
) -> dict[str, Any]:
    config: dict[str, Any] = {"waitType": wait_type}
    if wait_type == "timer":
        value, unit = _duration_pair(duration_value, duration_unit, field_name="duration", tool_name=tool_name)
        config.update({"durationValue": value, "durationUnit": unit})
    elif wait_type == "date":
        config["targetDate"] = _future_rfc3339_datetime(target_date, "target_date", tool_name)
    elif wait_type == "event":
        exact_source, exact_event_type = _event_id_pair(
            event_id,
            field_name="event_id",
            tool_name=tool_name,
            required=True,
        )
        config["source"] = exact_source
        config["eventType"] = exact_event_type
        config["eventFilter"] = _event_filter(event_filter, "event_filter", tool_name)
    else:
        raise _tool_error(tool_name, "wait_type must be one of timer, date, event")
    return config


def _branch_config(branch: WaitBranchInput, *, index: int, tool_name: str) -> dict[str, Any]:
    config = _wait_config(
        wait_type=branch.wait_type,
        duration_value=branch.duration_value,
        duration_unit=branch.duration_unit,
        target_date=branch.target_date,
        event_id=branch.event_id,
        event_filter=branch.event_filter,
        tool_name=f"{tool_name} branch {index}",
    )
    config["id"] = branch.id
    config["label"] = branch.label or branch.id
    return config


def _check_in_after_seconds(value: int | None, *, tool_name: str) -> int:
    if value is None:
        return GOAL_DEFAULT_WAIT_CHECK_IN_SECONDS
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _tool_error(tool_name, "check_in_after_seconds must be positive")
    if value * 1000 > _MAX_DURATION_MS:
        raise _tool_error(tool_name, "check_in_after_seconds cannot exceed 366 days")
    return value


def _check_in_branch_config(*, branch_id: str = "check_in", check_in_after_seconds: int) -> dict[str, Any]:
    return {
        "id": branch_id,
        "label": "Check in and reassess",
        "waitType": "timer",
        "durationValue": check_in_after_seconds,
        "durationUnit": "seconds",
    }


def _should_add_check_in_branch(config: dict[str, Any]) -> bool:
    return config.get("waitType") == "event"


def _condition_branch_config(config: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "condition_met",
        "label": "Condition met",
        **config,
    }


def _branch_has_scheduled_fire(config: dict[str, Any]) -> bool:
    return config.get("waitType") in {"timer", "date"}


def _check_in_branch_id(existing_ids: set[str]) -> str:
    if "check_in" not in existing_ids:
        return "check_in"
    for index in range(2, 10):
        candidate = f"check_in_{index}"
        if candidate not in existing_ids:
            return candidate
    raise ValueError("could not allocate check-in branch id")


def _ensure_check_in_branch(
    branch_configs: list[dict[str, Any]],
    *,
    check_in_after_seconds: int,
    tool_name: str,
) -> tuple[list[dict[str, Any]], bool]:
    if any(_branch_has_scheduled_fire(branch) for branch in branch_configs):
        return branch_configs, False
    if len(branch_configs) >= _MAX_WAIT_BRANCHES_WITH_CHECK_IN:
        raise _tool_error(
            tool_name,
            "wait_for_any needs room for an automatic check-in branch when all branches wait on external events",
        )
    branch_id = _check_in_branch_id({branch["id"] for branch in branch_configs})
    return [
        *branch_configs,
        _check_in_branch_config(branch_id=branch_id, check_in_after_seconds=check_in_after_seconds),
    ], True


def _expected_event_for_branches(branch_configs: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "waitType": "race",
        "branches": [{"id": branch["id"], "waitType": branch["waitType"]} for branch in branch_configs],
    }


def _expected_event_for_config(config: dict[str, Any]) -> dict[str, Any]:
    if config["waitType"] == "event":
        return {"waitType": "event", "source": config["source"], "eventType": config["eventType"]}
    return {"waitType": config["waitType"]}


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
    metadata: dict[str, Any] | None,
    expected_event: dict[str, Any] | None = None,
    metadata_primitive: str | None = None,
    notices: list[str] | None = None,
) -> dict[str, Any]:
    expected_fire_at = _expected_fire_at_for_primitive(primitive, config)
    health_check_at = _health_check_at(expected_fire_at)
    metadata_payload = _base_metadata(
        metadata,
        primitive=metadata_primitive or primitive,
        conversation_id=conversation_id,
        tool_name=tool_name,
    )
    if expected_fire_at is not None:
        metadata_payload["expectedFireAt"] = expected_fire_at.isoformat()
    metadata_payload["healthCheckAt"] = health_check_at.isoformat()
    signature = {"config": config}
    await _reject_duplicate_active_wait(goal_id=snapshot.goal.id, signature=signature, tool_name=tool_name)
    metadata_payload[_WAIT_SIGNATURE_METADATA_KEY] = signature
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
    )
    return _tool_response(result, primitive=primitive, notices=notices)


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
        metadata=metadata,
    )


@tool(
    name="wait_until",
    agent=["MainAgent"],
    label="Wait Until",
    description=("Pause the active goal until one timer, date, or catalogued workflow event signal is satisfied."),
    tags=["goal", "wait", "event"],
    group="Goals",
    icon="agentic-playbook",
    progress_updates=(("goal_wait_queued", "Setting the goal to wait..."),),
)
async def wait_until(
    purpose: Purpose,
    wait_type: WaitTypeInput,
    duration_value: WaitDurationValue | None = None,
    duration_unit: WaitDurationUnit = None,
    target_date: TargetDateInput = None,
    event_id: EventId = None,
    event_filter: EventFilterInput = None,
    check_in_after_seconds: CheckInAfterSeconds = None,
    metadata: JsonObjectInput = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Wait for one timer, date, or catalogued event signal, then resume the active goal."""
    tool_name = "wait_until"
    _reject_removed_wait_args(kwargs, tool_name=tool_name)
    user_id, call_id, conversation_id, snapshot = await _active_goal_context(kwargs, tool_name=tool_name)
    config = _wait_config(
        wait_type=wait_type,
        duration_value=duration_value,
        duration_unit=duration_unit,
        target_date=target_date,
        event_id=event_id,
        event_filter=event_filter,
        tool_name=tool_name,
    )
    expected_event = _expected_event_for_config(config)
    primitive: GoalWorkflowPrimitiveType = "wait_until"
    request_config = config
    request_metadata = _json_object(metadata, "metadata", tool_name)
    notices: list[str] = []
    if _should_add_check_in_branch(config):
        check_in_seconds = _check_in_after_seconds(check_in_after_seconds, tool_name=tool_name)
        primitive = "wait_for_any"
        branch_configs, _auto_check_in_added = _ensure_check_in_branch(
            [_condition_branch_config(config)],
            check_in_after_seconds=check_in_seconds,
            tool_name=tool_name,
        )
        request_config = {"branches": branch_configs}
        expected_event = _expected_event_for_branches(branch_configs)
        request_metadata["autoCheckIn"] = True
        request_metadata["autoCheckInSeconds"] = check_in_seconds
    elif check_in_after_seconds is not None:
        ignored_seconds = _check_in_after_seconds(check_in_after_seconds, tool_name=tool_name)
        request_metadata["ignoredCheckInAfterSeconds"] = ignored_seconds
        notices.append("check_in_after_seconds ignored because this wait already has a scheduled timer/date fire.")
    await _validate_event_wait_fields(request_config, tool_name=tool_name)
    return await _request_primitive(
        primitive=primitive,
        tool_name=tool_name,
        purpose=purpose,
        config=request_config,
        user_id=user_id,
        call_id=call_id,
        conversation_id=conversation_id,
        snapshot=snapshot,
        metadata=request_metadata,
        expected_event=expected_event,
        metadata_primitive=tool_name,
        notices=notices,
    )


@tool(
    name="wait_for_any",
    agent=["MainAgent"],
    label="Wait For Any",
    description=(
        "Pause the active goal until the first of several timer, date, or catalogued workflow event branches wins."
    ),
    tags=["goal", "wait", "race"],
    group="Goals",
    icon="agentic-playbook",
    progress_updates=(("goal_wait_queued", "Setting the goal to wait..."),),
)
async def wait_for_any(
    purpose: Purpose,
    branches: WaitBranchList,
    check_in_after_seconds: CheckInAfterSeconds = None,
    metadata: JsonObjectInput = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Wait for whichever branch happens first, then resume the active goal."""
    tool_name = "wait_for_any"
    _reject_removed_wait_args(kwargs, tool_name=tool_name)
    user_id, call_id, conversation_id, snapshot = await _active_goal_context(kwargs, tool_name=tool_name)
    parsed_branches = [
        _wait_branch_input(branch, index=index, tool_name=tool_name) for index, branch in enumerate(branches)
    ]
    branch_configs = [
        _branch_config(branch, index=index, tool_name=tool_name) for index, branch in enumerate(parsed_branches)
    ]
    if len({branch["id"] for branch in branch_configs}) != len(branch_configs):
        raise _tool_error(tool_name, "branch ids must be unique")
    has_scheduled_branch = any(_branch_has_scheduled_fire(branch) for branch in branch_configs)
    check_in_seconds = _check_in_after_seconds(check_in_after_seconds, tool_name=tool_name)
    branch_configs, auto_check_in_added = _ensure_check_in_branch(
        branch_configs,
        check_in_after_seconds=check_in_seconds,
        tool_name=tool_name,
    )
    request_metadata = _json_object(metadata, "metadata", tool_name)
    notices: list[str] = []
    if auto_check_in_added:
        request_metadata["autoCheckIn"] = True
        request_metadata["autoCheckInSeconds"] = check_in_seconds
    elif check_in_after_seconds is not None and has_scheduled_branch:
        request_metadata["ignoredCheckInAfterSeconds"] = check_in_seconds
        notices.append("check_in_after_seconds ignored because wait_for_any already has a scheduled timer/date branch.")
    expected_event = _expected_event_for_branches(branch_configs)
    request_config = {"branches": branch_configs}
    await _validate_event_wait_fields(request_config, tool_name=tool_name)
    return await _request_primitive(
        primitive="wait_for_any",
        tool_name=tool_name,
        purpose=purpose,
        config=request_config,
        user_id=user_id,
        call_id=call_id,
        conversation_id=conversation_id,
        snapshot=snapshot,
        metadata=request_metadata,
        expected_event=expected_event,
        metadata_primitive=tool_name,
        notices=notices,
    )
