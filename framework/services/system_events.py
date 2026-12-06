"""Canonical durable conversation system-event contract.

The registry owns event names, model-history visibility, timeline visibility,
wire metadata, and the internal actions each event may expose. Producers call
``write_system_event`` rather than rebuilding the ``<system_events>`` envelope
or its reserved metadata independently.

``ConversationService.add_system_event_part`` remains the low-level storage
primitive because Agent Lab intentionally uses ``part_type='system_event'`` as
prompt storage rather than as a customer-facing timeline event.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, ValidationInfo, field_validator

from framework.database.base import ConversationPartData
from framework.goals.transition_events import GOAL_TRANSITION_BLOCK_NAME

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from framework.database.postgresql import PostgreSQLDatabase

SYSTEM_EVENT_VERSION = 1


class SystemEventKind(StrEnum):
    ARTIFACT_ACTION = "artifact_action"
    ARTIFACT_SUMMARY = "artifact_summary"
    ARTIFACT_VALIDATION = "artifact_validation"
    CHAT_CONFIGURATION_CHANGED = "chat_configuration_changed"
    GOAL_COMPLETED = "goal_completed"
    GOAL_TRANSITION = "goal_transition"
    HISTORY_COMPACTION_CONTEXT = "history_compaction_context"
    HISTORY_COMPACTION_VISIBLE = "history_compaction_visible"
    ASSIGNED_TOOL_UNAVAILABLE = "assigned_tool_unavailable"
    MODEL_FALLBACK = "model_fallback"
    MODEL_SETTING_OMITTED = "model_setting_omitted"
    QUESTION_ANSWERED_ASYNC = "question_answered_async"
    INTEGRATION_CONNECTED = "integration_connected"
    USER_CANCELLATION = "user_cancellation"
    WIKI_UPDATE = "wiki_update"


class SystemEventTriggerType(StrEnum):
    ARTIFACT_ACTION = "artifact_action"
    ARTIFACT_SUMMARY = "artifact_summary"
    ARTIFACT_VALIDATION = "artifact_validation"
    CHAT_CONFIGURATION_CHANGED = "chat_configuration_changed"
    GOAL_COMPLETED = "goal_completed"
    GOAL_TRANSITION = "goal_transition"
    HISTORY_COMPACTION = "history_compaction"
    ASSIGNED_TOOL_UNAVAILABLE = "assigned_tool_unavailable"
    MODEL_FALLBACK = "model_fallback"
    MODEL_SETTING_OMITTED = "model_setting_omitted"
    QUESTION_ANSWERED = "question_answered"
    INTEGRATION_CONNECTED = "integration_connected"
    USER_CANCELLATION = "user_cancellation"
    WIKI_UPDATE = "wiki_update"


class SystemEventTimelinePosition(StrEnum):
    SEQUENCE = "sequence"
    BEFORE_TURN_USER = "before_turn_user"


class SystemEventInternalActionType(StrEnum):
    OPEN_ARTIFACT = "open_artifact"
    OPEN_CONVERSATION_GOAL = "open_conversation_goal"
    OPEN_WIKI_PAGE = "open_wiki_page"


class _ExactInternalAction(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    label: str

    @field_validator("label")
    @classmethod
    def validate_label(cls, value: str) -> str:
        if not value or value.strip() != value:
            raise ValueError("internal action label must be a non-empty exact string")
        return value


class OpenArtifactSystemEventAction(_ExactInternalAction):
    type: Literal["open_artifact"] = "open_artifact"
    artifact_id: str
    artifact_type: str

    @field_validator("artifact_id", "artifact_type")
    @classmethod
    def validate_artifact_fields(cls, value: str, info: ValidationInfo) -> str:
        if not value or value.strip() != value:
            raise ValueError(f"{info.field_name} must be a non-empty exact string")
        return value


class OpenConversationGoalSystemEventAction(_ExactInternalAction):
    type: Literal["open_conversation_goal"] = "open_conversation_goal"
    conversation_id: str

    @field_validator("conversation_id")
    @classmethod
    def validate_conversation_id(cls, value: str) -> str:
        if not value or value.strip() != value:
            raise ValueError("conversation_id must be a non-empty exact string")
        return value


class OpenWikiPageSystemEventAction(_ExactInternalAction):
    type: Literal["open_wiki_page"] = "open_wiki_page"
    path: str

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        if not value or value.strip() != value:
            raise ValueError("path must be a non-empty exact string")
        return value


SystemEventInternalAction = Annotated[
    OpenArtifactSystemEventAction | OpenConversationGoalSystemEventAction | OpenWikiPageSystemEventAction,
    Field(discriminator="type"),
]
_INTERNAL_ACTION_ADAPTER = TypeAdapter(SystemEventInternalAction)


@dataclass(frozen=True, slots=True)
class SystemEventDefinition:
    trigger_type: SystemEventTriggerType
    block_name: str
    show_in_timeline: bool
    show_in_history: bool
    timeline_position: SystemEventTimelinePosition = SystemEventTimelinePosition.SEQUENCE
    allowed_internal_actions: frozenset[SystemEventInternalActionType] = frozenset()
    timeline_string_fields: tuple[str, ...] = ()
    timeline_integer_fields: tuple[str, ...] = ()
    required_timeline_fields: frozenset[str] = frozenset()
    # User-authored input a running root agent must see before its next model
    # call rather than at the next user message.
    delivers_to_running_root: bool = False


QUESTION_REQUEST_ID_METADATA_KEY = "question_request_id"
QUESTION_ANSWERS_METADATA_KEY = "question_answers"

_CHAT_CONFIGURATION_TIMELINE_FIELDS = (
    "chat_change_kind",
    "chat_change_from_id",
    "chat_change_to_id",
    "chat_change_from",
    "chat_change_to",
    "chat_change_model_id",
    "chat_change_model_provider",
    "chat_change_reasoning_effort_from",
    "chat_change_reasoning_effort_to",
    "chat_change_reasoning_effort_from_display",
    "chat_change_reasoning_effort_to_display",
    "icon",
    "icon_color",
)

SYSTEM_EVENT_REGISTRY: dict[SystemEventKind, SystemEventDefinition] = {
    SystemEventKind.ARTIFACT_ACTION: SystemEventDefinition(
        trigger_type=SystemEventTriggerType.ARTIFACT_ACTION,
        block_name="artifact_action",
        show_in_timeline=True,
        show_in_history=True,
        allowed_internal_actions=frozenset({SystemEventInternalActionType.OPEN_ARTIFACT}),
        delivers_to_running_root=True,
    ),
    SystemEventKind.ARTIFACT_SUMMARY: SystemEventDefinition(
        trigger_type=SystemEventTriggerType.ARTIFACT_SUMMARY,
        block_name="artifact_summary",
        show_in_timeline=False,
        show_in_history=True,
    ),
    # The validation result for an artifact the model authored inline. It reaches the model as the
    # message after the withdrawn response and replays on later turns; the customer timeline never shows it.
    SystemEventKind.ARTIFACT_VALIDATION: SystemEventDefinition(
        trigger_type=SystemEventTriggerType.ARTIFACT_VALIDATION,
        block_name="artifact_validation",
        show_in_timeline=False,
        show_in_history=True,
    ),
    SystemEventKind.CHAT_CONFIGURATION_CHANGED: SystemEventDefinition(
        trigger_type=SystemEventTriggerType.CHAT_CONFIGURATION_CHANGED,
        block_name="chat_configuration_changed",
        show_in_timeline=True,
        show_in_history=False,
        timeline_position=SystemEventTimelinePosition.BEFORE_TURN_USER,
        timeline_string_fields=_CHAT_CONFIGURATION_TIMELINE_FIELDS,
    ),
    # The completion card is the customer-facing timeline entry. It is kept out
    # of model history because the goal-transition event written by the same
    # checkpoint already carries completion plus the full final goal state;
    # replaying both would say the same thing twice in a row.
    SystemEventKind.ASSIGNED_TOOL_UNAVAILABLE: SystemEventDefinition(
        trigger_type=SystemEventTriggerType.ASSIGNED_TOOL_UNAVAILABLE,
        block_name="assigned_tool_unavailable",
        show_in_timeline=True,
        show_in_history=False,
    ),
    SystemEventKind.MODEL_FALLBACK: SystemEventDefinition(
        trigger_type=SystemEventTriggerType.MODEL_FALLBACK,
        block_name="model_fallback",
        show_in_timeline=True,
        show_in_history=False,
        timeline_string_fields=("requested_model", "effective_model", "fallback_reason"),
        required_timeline_fields=frozenset({"requested_model", "effective_model", "fallback_reason"}),
    ),
    SystemEventKind.MODEL_SETTING_OMITTED: SystemEventDefinition(
        trigger_type=SystemEventTriggerType.MODEL_SETTING_OMITTED,
        block_name="model_setting_omitted",
        show_in_timeline=True,
        show_in_history=False,
        timeline_string_fields=("effective_model", "setting"),
        required_timeline_fields=frozenset({"effective_model", "setting"}),
    ),
    SystemEventKind.GOAL_COMPLETED: SystemEventDefinition(
        trigger_type=SystemEventTriggerType.GOAL_COMPLETED,
        block_name="goal_completed",
        show_in_timeline=True,
        show_in_history=False,
        allowed_internal_actions=frozenset({SystemEventInternalActionType.OPEN_CONVERSATION_GOAL}),
    ),
    # Goal state reaches the model only through these. They are history-only:
    # the goal panel and the completion card already own the customer timeline,
    # and every journal edit or armed wait would be timeline noise.
    SystemEventKind.GOAL_TRANSITION: SystemEventDefinition(
        trigger_type=SystemEventTriggerType.GOAL_TRANSITION,
        block_name=GOAL_TRANSITION_BLOCK_NAME,
        show_in_timeline=False,
        show_in_history=True,
    ),
    SystemEventKind.HISTORY_COMPACTION_CONTEXT: SystemEventDefinition(
        trigger_type=SystemEventTriggerType.HISTORY_COMPACTION,
        block_name="history_compacted",
        show_in_timeline=False,
        show_in_history=False,
        timeline_string_fields=("summary_text", "trigger_reason"),
        timeline_integer_fields=("covered_until_seq", "compacted_count"),
        required_timeline_fields=frozenset({"covered_until_seq", "compacted_count"}),
    ),
    SystemEventKind.HISTORY_COMPACTION_VISIBLE: SystemEventDefinition(
        trigger_type=SystemEventTriggerType.HISTORY_COMPACTION,
        block_name="history_compacted_visible",
        show_in_timeline=True,
        show_in_history=True,
        timeline_string_fields=("summary_text", "trigger_reason"),
        timeline_integer_fields=("covered_until_seq", "compacted_count"),
        required_timeline_fields=frozenset({"covered_until_seq", "compacted_count"}),
    ),
    SystemEventKind.INTEGRATION_CONNECTED: SystemEventDefinition(
        trigger_type=SystemEventTriggerType.INTEGRATION_CONNECTED,
        block_name="integration_connected",
        show_in_timeline=True,
        show_in_history=True,
        timeline_string_fields=("integration_action_request_id", "entry_id", "display_name", "account_label"),
        required_timeline_fields=frozenset({"integration_action_request_id", "entry_id", "display_name"}),
    ),
    SystemEventKind.QUESTION_ANSWERED_ASYNC: SystemEventDefinition(
        trigger_type=SystemEventTriggerType.QUESTION_ANSWERED,
        block_name="question_answered",
        show_in_timeline=True,
        show_in_history=True,
        timeline_string_fields=(QUESTION_REQUEST_ID_METADATA_KEY,),
        required_timeline_fields=frozenset({QUESTION_REQUEST_ID_METADATA_KEY}),
        delivers_to_running_root=True,
    ),
    SystemEventKind.USER_CANCELLATION: SystemEventDefinition(
        trigger_type=SystemEventTriggerType.USER_CANCELLATION,
        block_name="user_cancellation",
        show_in_timeline=True,
        show_in_history=True,
    ),
    SystemEventKind.WIKI_UPDATE: SystemEventDefinition(
        trigger_type=SystemEventTriggerType.WIKI_UPDATE,
        block_name="wiki_updated",
        show_in_timeline=True,
        show_in_history=True,
        allowed_internal_actions=frozenset({SystemEventInternalActionType.OPEN_WIKI_PAGE}),
    ),
}

_DEFINITION_BY_TRIGGER_TYPE: dict[str, SystemEventDefinition] = {}
for _definition in SYSTEM_EVENT_REGISTRY.values():
    _existing_definition = _DEFINITION_BY_TRIGGER_TYPE.setdefault(
        _definition.trigger_type.value,
        _definition,
    )
    if (
        _existing_definition.timeline_string_fields != _definition.timeline_string_fields
        or _existing_definition.timeline_integer_fields != _definition.timeline_integer_fields
        or _existing_definition.required_timeline_fields != _definition.required_timeline_fields
        or _existing_definition.allowed_internal_actions != _definition.allowed_internal_actions
        or _existing_definition.timeline_position != _definition.timeline_position
    ):
        raise RuntimeError(
            f"System-event variants for {_definition.trigger_type.value} must share one timeline contract"
        )

ROOT_MID_TURN_DELIVERY_TRIGGER_TYPES: frozenset[str] = frozenset(
    definition.trigger_type.value
    for definition in SYSTEM_EVENT_REGISTRY.values()
    if definition.delivers_to_running_root
)

_RESERVED_METADATA_KEYS = frozenset(
    {
        "internal_action",
        "show_in_history",
        "show_in_timeline",
        "system_event_version",
        "trigger_display",
        "trigger_type",
    }
)


@dataclass(frozen=True, slots=True)
class SystemEventTimelineProjection:
    metadata: dict[str, object]
    invalid_required_fields: tuple[str, ...] = ()
    invalid_internal_action: bool = False


@dataclass(frozen=True, slots=True)
class BuiltSystemEvent:
    content: str
    extra_metadata: dict[str, object]


def _exact_non_empty_string(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError(f"{field_name} must be a non-empty exact string")
    return value


def _internal_action_type(action: SystemEventInternalAction) -> SystemEventInternalActionType:
    return SystemEventInternalActionType(action.type)


def validate_system_event_internal_action(value: object) -> SystemEventInternalAction:
    """Validate one internal-action payload from durable metadata."""
    return _INTERNAL_ACTION_ADAPTER.validate_python(value)


def system_event_internal_action_payload(action: SystemEventInternalAction) -> dict[str, object]:
    return action.model_dump(mode="json")


def build_system_event(
    *,
    kind: SystemEventKind,
    trigger_display: str,
    body: str,
    attrs: Mapping[str, object | None] | None = None,
    metadata: Mapping[str, object] | None = None,
    internal_action: SystemEventInternalAction | None = None,
) -> BuiltSystemEvent:
    """Build one registered event for direct or transactional persistence."""
    from framework.prompts.system_context import (  # noqa: PLC0415  # LAYER-1: cycle, framework.prompts.system_context imports this module at load time
        system_event_block,
    )

    definition = SYSTEM_EVENT_REGISTRY[kind]
    display = _exact_non_empty_string(trigger_display, "trigger_display")
    if not isinstance(body, str) or not body.strip():
        raise ValueError("body must be a non-empty string")

    event_metadata = dict(metadata or {})
    reserved = sorted(_RESERVED_METADATA_KEYS.intersection(event_metadata))
    if reserved:
        raise ValueError(f"metadata contains reserved system-event fields: {', '.join(reserved)}")

    event_metadata.update(
        {
            "trigger_type": definition.trigger_type.value,
            "trigger_display": display,
            "show_in_timeline": definition.show_in_timeline,
            "show_in_history": definition.show_in_history,
            "system_event_version": SYSTEM_EVENT_VERSION,
        }
    )
    if internal_action is not None:
        action_type = _internal_action_type(internal_action)
        if action_type not in definition.allowed_internal_actions:
            raise ValueError(f"{action_type.value} is not allowed for {kind.value} system events")
        event_metadata["internal_action"] = system_event_internal_action_payload(internal_action)

    return BuiltSystemEvent(
        content=system_event_block(definition.block_name, body, attrs),
        extra_metadata=event_metadata,
    )


async def write_system_event(
    *,
    conversation_id: str,
    part_id: str,
    kind: SystemEventKind,
    trigger_display: str,
    body: str,
    attrs: Mapping[str, object | None] | None = None,
    metadata: Mapping[str, object] | None = None,
    internal_action: SystemEventInternalAction | None = None,
    parent_call_id: str | None = None,
    root_call_id: str | None = None,
) -> ConversationPartData:
    """Persist one registered durable conversation event."""
    event = build_system_event(
        kind=kind,
        trigger_display=trigger_display,
        body=body,
        attrs=attrs,
        metadata=metadata,
        internal_action=internal_action,
    )
    return await persist_built_system_event(
        conversation_id=conversation_id,
        part_id=part_id,
        event=event,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
    )


async def write_system_event_in_session(
    database: PostgreSQLDatabase,
    session: AsyncSession,
    *,
    conversation_id: str,
    part_id: str,
    kind: SystemEventKind,
    trigger_display: str,
    body: str,
    attrs: Mapping[str, object | None] | None = None,
    metadata: Mapping[str, object] | None = None,
    internal_action: SystemEventInternalAction | None = None,
) -> None:
    """Persist a canonical top-level event in the caller's database transaction."""
    event = build_system_event(
        kind=kind,
        trigger_display=trigger_display,
        body=body,
        attrs=attrs,
        metadata=metadata,
        internal_action=internal_action,
    )
    await database._upsert_system_event_parts(
        session,
        conversation_id=conversation_id,
        system_events=[{"part_id": part_id, "content": event.content, "extra_metadata": event.extra_metadata}],
    )


async def persist_built_system_event(
    *,
    conversation_id: str,
    part_id: str,
    event: BuiltSystemEvent,
    parent_call_id: str | None = None,
    root_call_id: str | None = None,
) -> ConversationPartData:
    """Persist an event already built for a shared transactional payload path."""
    from framework.services.conversation_service import ConversationService

    return await ConversationService.add_system_event_part(
        conversation_id=conversation_id,
        content=event.content,
        part_id=part_id,
        extra_metadata=event.extra_metadata,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
    )


def project_system_event_timeline_metadata(extra: Mapping[str, object]) -> SystemEventTimelineProjection:
    """Project stored event metadata onto the customer timeline wire contract."""
    raw_trigger_type = extra.get("trigger_type")
    trigger_type = raw_trigger_type if isinstance(raw_trigger_type, str) and raw_trigger_type else "system_event"
    metadata: dict[str, object] = {"trigger_type": trigger_type}

    trigger_display = extra.get("trigger_display")
    if isinstance(trigger_display, str) and trigger_display:
        metadata["trigger_display"] = trigger_display

    version = extra.get("system_event_version")
    if isinstance(version, int) and not isinstance(version, bool):
        metadata["system_event_version"] = version

    invalid_internal_action = False
    raw_internal_action = extra.get("internal_action")
    if raw_internal_action is not None:
        try:
            internal_action = validate_system_event_internal_action(raw_internal_action)
        except ValidationError:
            invalid_internal_action = True
        else:
            definition = _DEFINITION_BY_TRIGGER_TYPE.get(trigger_type)
            if definition is None or _internal_action_type(internal_action) not in definition.allowed_internal_actions:
                invalid_internal_action = True
            else:
                metadata["internal_action"] = system_event_internal_action_payload(internal_action)

    definition = _DEFINITION_BY_TRIGGER_TYPE.get(trigger_type)
    if definition is None:
        return SystemEventTimelineProjection(
            metadata=metadata,
            invalid_internal_action=invalid_internal_action,
        )

    invalid_required_fields: list[str] = []
    for field_name in definition.timeline_string_fields:
        value = extra.get(field_name)
        if isinstance(value, str) and value:
            metadata[field_name] = value
        elif field_name in definition.required_timeline_fields:
            invalid_required_fields.append(field_name)

    for field_name in definition.timeline_integer_fields:
        value = extra.get(field_name)
        if isinstance(value, int) and not isinstance(value, bool):
            metadata[field_name] = value
        elif field_name in definition.required_timeline_fields:
            invalid_required_fields.append(field_name)

    return SystemEventTimelineProjection(
        metadata=metadata,
        invalid_required_fields=tuple(invalid_required_fields),
        invalid_internal_action=invalid_internal_action,
    )


def system_event_timeline_position(extra: Mapping[str, object]) -> SystemEventTimelinePosition:
    """Return the registered position for one durable timeline event."""
    trigger_type = extra.get("trigger_type")
    if not isinstance(trigger_type, str):
        return SystemEventTimelinePosition.SEQUENCE
    definition = _DEFINITION_BY_TRIGGER_TYPE.get(trigger_type)
    if definition is None:
        return SystemEventTimelinePosition.SEQUENCE
    return definition.timeline_position


__all__ = [
    "OpenArtifactSystemEventAction",
    "OpenConversationGoalSystemEventAction",
    "OpenWikiPageSystemEventAction",
    "BuiltSystemEvent",
    "QUESTION_ANSWERS_METADATA_KEY",
    "QUESTION_REQUEST_ID_METADATA_KEY",
    "ROOT_MID_TURN_DELIVERY_TRIGGER_TYPES",
    "SYSTEM_EVENT_REGISTRY",
    "SYSTEM_EVENT_VERSION",
    "SystemEventDefinition",
    "SystemEventInternalAction",
    "SystemEventInternalActionType",
    "SystemEventKind",
    "SystemEventTimelineProjection",
    "SystemEventTimelinePosition",
    "SystemEventTriggerType",
    "build_system_event",
    "persist_built_system_event",
    "project_system_event_timeline_metadata",
    "system_event_internal_action_payload",
    "system_event_timeline_position",
    "validate_system_event_internal_action",
    "write_system_event",
    "write_system_event_in_session",
]
