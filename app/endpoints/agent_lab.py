"""Agent Lab endpoints.

Agent Lab is a lightweight comparison surface over existing AgentFlow conversations:
one parent lab conversation stores the session, and one lane conversation per
selected agent stores that agent's normal persisted response history.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Literal
import uuid

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.endpoints.conversation_title_generation import (
    generate_title_background,
    log_title_generation_error,
    title_service,
)
from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.shared import AgentRuntimeOverrides
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from framework.agents.agent_factory import AgentFactory
from framework.agents.display_name import resolve_agent_display_name
from framework.agents.sub_agent import SubAgent as SubAgentBase
from framework.database.base import (
    AGENT_LAB_ORIGIN_TYPE,
    AGENT_TEXT_PART_TYPE,
    ConversationData,
    ConversationGrantAccessLevel,
    ConversationRunData,
    ConversationRunStatus,
)
from framework.database.connection import get_database
from framework.llm.model_registry import supports_top_p
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import AGENT_TOOL_COUNT_DESCRIPTION, AgentConfig
from framework.services.access_control_service import require_conversation_access
from framework.services.agent_lab_conversations import (
    AGENT_LAB_CHILD_RECORD_TYPE,
    AGENT_LAB_METADATA_KEY,
    AGENT_LAB_RECORD_TYPE_KEY,
    AGENT_LAB_SESSION_RECORD_TYPE,
    agent_lab_child_session_id,
    is_agent_lab_session_conversation,
)
from framework.services.agent_tool_assignment_service import (
    ActiveAgentToolAssignments,
    get_active_agent_tool_assignments,
    require_active_agent_tool_assignments,
)
from framework.services.conversation_service import ConversationService
from framework.services.subagent_service import SubAgentService
from framework.services.tenant_config_service import get_agent_display_name_overrides
from framework.services.tenant_llm_service import TenantModelPolicyError, resolve_tenant_model
from framework.utils.async_tasks import fire_and_forget
from framework.utils.icon_resolver import get_icon_metadata

router = APIRouter(prefix="/agent-lab", tags=["Agent Lab"])
logger = get_logger()

_AGENT_LAB_EVENT_KEY = "agent_lab_event"
_AGENT_LAB_MESSAGE_EVENT = "message"
_MIN_TARGETS = 1
_MAX_TARGETS = 3
_TITLE_MAX_CHARS = 120
_PROMPT_MAX_CHARS = 20000
_SESSION_MESSAGE_PART_LIMIT = 100
_LANE_ORIGIN_ID_PREFIX = AGENT_LAB_METADATA_KEY
_DEFAULT_AGENT_LAB_TITLE = "Agent Lab"
_DEFAULT_CONVERSATION_TITLE = "New Conversation"
_TITLE_MODE_AUTO = "auto"
_TITLE_MODE_MANUAL = "manual"
_OBSERVED_RESPONSE_MAX_CHARS = 100_000


def _runtime_defaults_from_agent_config(agent: AgentConfig) -> AgentRuntimeOverrides | None:
    """Snapshot the runtime settings that Agent Lab can vary per lane."""
    values = {
        field_name: agent.llm_config[field_name]
        for field_name in AgentRuntimeOverrides.model_fields
        if field_name in agent.llm_config
    }
    values["enable_reflection"] = agent.enable_reflection
    values["memory_policy"] = agent.memory_policy
    try:
        return AgentRuntimeOverrides.model_validate(values)
    except Exception as exc:  # noqa: BLE001 - catalog data must not break target discovery.
        logger.warning(
            f"Could not snapshot runtime defaults for Agent Lab agent '{agent.id or agent.name}': {exc}",
            event="agent_lab_runtime_defaults_snapshot_failed",
            data={"agent_id": agent.id, "agent_name": agent.name},
        )
        return None


class AgentLabStoredTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    kind: Literal["agent", "sub_agent"]
    agent_id: str
    parent_agent_id: str | None = None
    name: str
    display_name: str
    description: str = ""
    icon: str | None = None
    icon_type: str | None = None
    icon_display: str | None = None
    icon_color: str | None = None
    runtime_defaults: AgentRuntimeOverrides | None = None
    runtime_overrides: AgentRuntimeOverrides | None = None


class AgentLabTarget(AgentLabStoredTarget):
    tool_count: int = Field(description=AGENT_TOOL_COUNT_DESCRIPTION)
    is_available: bool = True


class AgentLabLane(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_id: str
    conversation_id: str


class AgentLabStoredMessageLane(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_id: str
    conversation_id: str
    message_id: str
    content: str = ""
    observed: bool = False
    runtime_overrides: AgentRuntimeOverrides | None = None
    recommended: bool = False
    recommended_reason: str | None = Field(default=None, max_length=2000)


class AgentLabMessageLane(AgentLabStoredMessageLane):
    status: ConversationRunStatus | Literal["idle", "dispatch_pending"] | None = None
    error_info: dict[str, Any] | None = None


class AgentLabMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    prompt: str
    created_at: str
    lanes: list[AgentLabMessageLane]


class AgentLabSession(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    title: str
    created_at: str
    updated_at: str
    targets: list[AgentLabTarget]
    lanes: list[AgentLabLane]
    source_conversation_id: str | None = None
    source_seed: AgentLabSeedAudit | None = None
    messages: list[AgentLabMessage] = Field(default_factory=list)
    messages_has_more: bool = False
    read_only: bool = False


class AgentLabTargetListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    targets: list[AgentLabTarget]


class AgentLabSessionListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sessions: list[AgentLabSession]
    total: int
    limit: int
    offset: int


def _validate_exact_string(value: str, field_name: str, *, max_chars: int | None = None) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    if not value:
        raise ValueError(f"{field_name} cannot be empty")
    if value != value.strip():
        raise ValueError(f"{field_name} cannot include leading or trailing whitespace")
    if max_chars is not None and len(value) > max_chars:
        raise ValueError(f"{field_name} cannot exceed {max_chars} characters")
    return value


class AgentLabSeedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_conversation_id: str
    source_assistant_part_id: str
    source_user_part_id: str
    source_agent_id: str

    @field_validator(
        "source_conversation_id",
        "source_assistant_part_id",
        "source_user_part_id",
        "source_agent_id",
    )
    @classmethod
    def validate_ids(cls, value: str, info) -> str:
        return _validate_exact_string(value, info.field_name, max_chars=128)


class AgentLabSeed(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_conversation_id: str
    source_assistant_part_id: str
    source_user_part_id: str
    source_agent_id: str
    prompt: str
    response: str
    source_runtime_defaults: AgentRuntimeOverrides | None = None


class AgentLabSeedAudit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_conversation_id: str
    source_assistant_part_id: str
    source_user_part_id: str
    source_agent_id: str
    source_runtime_defaults: AgentRuntimeOverrides | None = None


class AgentLabCreateSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=_TITLE_MAX_CHARS)
    target_ids: list[str]
    seed: AgentLabSeedRequest | None = None

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_exact_string(value, "title", max_chars=_TITLE_MAX_CHARS)

    @field_validator("target_ids")
    @classmethod
    def validate_target_ids(cls, value: list[str]) -> list[str]:
        if not isinstance(value, list):
            raise ValueError("target_ids must be a list")
        return [_validate_exact_string(item, "target_ids item") for item in value]

    @model_validator(mode="after")
    def validate_target_count(self) -> AgentLabCreateSessionRequest:
        if len(self.target_ids) < _MIN_TARGETS:
            raise ValueError(f"target_ids must contain at least {_MIN_TARGETS} target")
        if len(self.target_ids) > _MAX_TARGETS:
            raise ValueError(f"target_ids cannot contain more than {_MAX_TARGETS} targets")
        return self


class AgentLabTargetMutationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_id: str

    @field_validator("target_id")
    @classmethod
    def validate_target_id(cls, value: str) -> str:
        return _validate_exact_string(value, "target_id")


class AgentLabCreateMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(..., max_length=_PROMPT_MAX_CHARS)

    @field_validator("message")
    @classmethod
    def validate_message(cls, value: str) -> str:
        return _validate_exact_string(value, "message", max_chars=_PROMPT_MAX_CHARS)


class AgentLabCreateMessageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: AgentLabMessage


class AgentLabUpdateTargetOverridesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runtime_overrides: AgentRuntimeOverrides | None

    @model_validator(mode="after")
    def validate_runtime_overrides(self) -> AgentLabUpdateTargetOverridesRequest:
        if self.runtime_overrides is not None and not self.runtime_overrides.model_dump(exclude_none=True):
            raise ValueError("runtime_overrides must be null or include at least one override")
        return self


class AgentLabUpdateMessageLaneRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: str
    recommended: bool | None = None
    recommended_reason: str | None = Field(default=None, max_length=2000)

    @field_validator("message_id")
    @classmethod
    def validate_message_id(cls, value: str) -> str:
        return _validate_exact_string(value, "message_id")

    @field_validator("recommended_reason")
    @classmethod
    def validate_recommended_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_exact_string(value, "recommended_reason", max_chars=2000)


class AgentLabUpdateMessageLaneResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lane: AgentLabStoredMessageLane


def _stored_message_lane_payload(lane: AgentLabStoredMessageLane) -> dict[str, Any]:
    payload = lane.model_dump()
    if not lane.content:
        payload.pop("content", None)
    if not lane.observed:
        payload.pop("observed", None)
    if lane.runtime_overrides is None:
        payload.pop("runtime_overrides", None)
    else:
        payload["runtime_overrides"] = lane.runtime_overrides.model_dump(exclude_none=True)
    return payload


def _iso(value: datetime | None) -> str:
    if value is None:
        return datetime.now(timezone.utc).isoformat()
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc).isoformat()
    return value.astimezone(timezone.utc).isoformat()


def _agent_lab_payload(conversation: ConversationData) -> dict[str, Any]:
    payload = conversation.metadata.get(AGENT_LAB_METADATA_KEY)
    if not isinstance(payload, dict):
        if AGENT_LAB_METADATA_KEY in conversation.metadata:
            logger.warning(
                f"Malformed Agent Lab metadata for conversation: {conversation.id}",
                event="agent_lab_metadata_invalid",
                data={
                    "conversation_id": conversation.id,
                    "payload_type": type(payload).__name__,
                },
            )
        return {}
    if payload.get(AGENT_LAB_RECORD_TYPE_KEY) != AGENT_LAB_SESSION_RECORD_TYPE:
        return {}
    return payload


def _stored_target_payload(target: AgentLabStoredTarget) -> dict[str, Any]:
    """Serialize only the target snapshot fields owned by Agent Lab."""
    return target.model_dump(exclude={"tool_count", "is_available"}, exclude_none=True)


def _agent_lab_metadata(
    *,
    targets: list[AgentLabTarget],
    lanes: list[AgentLabLane],
    title_mode: str,
    source_conversation_id: str | None = None,
    source_seed: AgentLabSeedAudit | None = None,
) -> dict[str, Any]:
    payload = {
        AGENT_LAB_METADATA_KEY: {
            AGENT_LAB_RECORD_TYPE_KEY: AGENT_LAB_SESSION_RECORD_TYPE,
            "targets": [_stored_target_payload(target) for target in targets],
            "lanes": [lane.model_dump() for lane in lanes],
            "title_mode": title_mode,
        }
    }
    if source_conversation_id is not None:
        payload[AGENT_LAB_METADATA_KEY]["source_conversation_id"] = source_conversation_id
    if source_seed is not None:
        payload[AGENT_LAB_METADATA_KEY]["source_seed"] = source_seed.model_dump(exclude_none=True)
    return payload


def _conversation_title(conversation: ConversationData) -> str:
    return conversation.title if isinstance(conversation.title, str) else ""


def _agent_lab_should_auto_title(conversation: ConversationData) -> bool:
    payload = _agent_lab_payload(conversation)
    title_mode = payload.get("title_mode")
    if title_mode == _TITLE_MODE_MANUAL:
        return False

    return _conversation_title(conversation).strip() in {_DEFAULT_CONVERSATION_TITLE, _DEFAULT_AGENT_LAB_TITLE}


async def _schedule_agent_lab_title_generation(
    conversation: ConversationData,
    seed_message: str,
    *,
    user_id: str,
) -> None:
    if not _agent_lab_should_auto_title(conversation):
        return

    title = _conversation_title(conversation).strip()
    on_error = log_title_generation_error(
        conversation.id,
        extra_data={"surface": "agent_lab", "user_id": user_id},
    )
    if title and title != _DEFAULT_CONVERSATION_TITLE:
        try:
            await title_service.set_title(conversation.id, _DEFAULT_CONVERSATION_TITLE)
        except Exception as exc:  # noqa: BLE001 - title setup must not fail the persisted chat turn.
            on_error(exc)
            return

    fire_and_forget(
        generate_title_background(conversation.id, seed_message),
        description="generate conversation title",
        on_error=on_error,
    )


def _target_from_agent_config(
    agent: AgentConfig,
    tool_assignments: ActiveAgentToolAssignments,
    *,
    agent_id: str,
    kind: Literal["agent", "sub_agent"],
    parent_agent_id: str | None = None,
    tenant_override: str | None = None,
) -> AgentLabTarget:
    icon_metadata = get_icon_metadata(
        icon=agent.icon,
        icon_type=agent.icon_type,
        icon_color=agent.icon_color,
    )
    return AgentLabTarget(
        id=agent_id,
        kind=kind,
        agent_id=agent_id,
        parent_agent_id=parent_agent_id,
        name=agent.name,
        display_name=resolve_agent_display_name(
            name=agent.name,
            decorator_label=getattr(agent, "label", None),
            tenant_override=tenant_override,
        ),
        description=agent.description or "",
        icon=icon_metadata.get("icon"),
        icon_type=icon_metadata.get("type"),
        icon_display=icon_metadata.get("display"),
        icon_color=agent.icon_color,
        tool_count=tool_assignments.tool_count,
        runtime_defaults=_runtime_defaults_from_agent_config(agent),
    )


def _internal_system_sub_agent_names() -> set[str]:
    AgentFactory.ensure_implementations_registered()
    internal_names: set[str] = set()
    for agent_name, implementation in AgentFactory.list_implementations().items():
        try:
            is_sub_agent = issubclass(implementation, SubAgentBase)
        except TypeError:
            continue
        if is_sub_agent and not getattr(implementation, "_parent_agent_names", []):
            internal_names.add(agent_name)
    return internal_names


async def _active_sub_agent_anchor_parent_ids(agents: list[AgentConfig]) -> dict[str, str]:
    """Choose one deterministic active parent for each Agent Lab sub-agent route."""
    active_agent_ids = {agent.id for agent in agents if agent.id}
    parent_ids_by_child = await SubAgentService.list_active_parent_ids_by_child()
    anchor_parent_ids: dict[str, str] = {}
    for child_id, parent_ids in parent_ids_by_child.items():
        if child_id not in active_agent_ids:
            continue
        anchor_parent_id = next((parent_id for parent_id in parent_ids if parent_id in active_agent_ids), None)
        if anchor_parent_id is not None:
            anchor_parent_ids[child_id] = anchor_parent_id
    return anchor_parent_ids


def _is_hidden_unparented_agent(agent: AgentConfig, internal_system_sub_agent_names: set[str]) -> bool:
    metadata = agent.metadata or {}
    if isinstance(metadata, dict) and metadata.get("ui_created") is True:
        return True
    return agent.is_system_agent and agent.name in internal_system_sub_agent_names


async def _agent_lab_targets() -> list[AgentLabTarget]:
    db = await get_database()
    agents = await db.list_agents(limit=None, active_only=True)
    overrides = await get_agent_display_name_overrides()
    parent_ids_by_child = await _active_sub_agent_anchor_parent_ids(agents)
    internal_system_sub_agent_names = _internal_system_sub_agent_names()
    assignments_by_agent_id = await get_active_agent_tool_assignments(
        db,
        [agent.id for agent in agents if agent.id],
    )

    targets: list[AgentLabTarget] = []
    seen_agent_ids: set[str] = set()
    for agent in agents:
        if not agent.id or agent.id in seen_agent_ids:
            continue
        parent_agent_id = parent_ids_by_child.get(agent.id)
        if parent_agent_id is None and _is_hidden_unparented_agent(agent, internal_system_sub_agent_names):
            continue
        targets.append(
            _target_from_agent_config(
                agent,
                require_active_agent_tool_assignments(assignments_by_agent_id, agent.id),
                agent_id=agent.id,
                kind="sub_agent" if parent_agent_id else "agent",
                parent_agent_id=parent_agent_id,
                tenant_override=overrides.get(agent.name),
            )
        )
        seen_agent_ids.add(agent.id)
    return targets


async def _available_agent_lab_agent_ids() -> set[str]:
    return {target.agent_id for target in await _agent_lab_targets()}


async def _resolve_targets(target_ids: list[str]) -> list[AgentLabTarget]:
    targets_by_id = {target.id: target for target in await _agent_lab_targets()}
    missing = [target_id for target_id in target_ids if target_id not in targets_by_id]
    if missing:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Unknown Agent Lab targets: {missing}")
    occurrences: dict[str, int] = {}
    resolved: list[AgentLabTarget] = []
    for target_id in target_ids:
        occurrence = occurrences.get(target_id, 0) + 1
        occurrences[target_id] = occurrence
        target = targets_by_id[target_id]
        if occurrence > 1:
            target = target.model_copy(update={"id": f"{target.id}__agent_lab_slot_{occurrence}"})
        resolved.append(target)
    return resolved


def _stored_targets(
    conversation: ConversationData,
    *,
    payload: dict[str, Any] | None = None,
) -> list[AgentLabStoredTarget]:
    raw_targets = (payload if payload is not None else _agent_lab_payload(conversation)).get("targets")
    if not isinstance(raw_targets, list):
        return []
    return [AgentLabStoredTarget.model_validate(item) for item in raw_targets]


def _conversation_lanes(
    conversation: ConversationData,
    *,
    payload: dict[str, Any] | None = None,
) -> list[AgentLabLane]:
    raw_lanes = (payload if payload is not None else _agent_lab_payload(conversation)).get("lanes")
    if not isinstance(raw_lanes, list):
        return []
    return [AgentLabLane.model_validate(item) for item in raw_lanes]


def _conversation_to_session(
    conversation: ConversationData,
    assignments_by_agent_id: dict[str, ActiveAgentToolAssignments],
    messages: list[AgentLabMessage] | None = None,
    *,
    messages_has_more: bool = False,
    available_agent_ids: set[str],
) -> AgentLabSession:
    payload = _agent_lab_payload(conversation)
    stored_targets = _stored_targets(conversation, payload=payload)
    visible_stored_targets = stored_targets[:_MAX_TARGETS]
    visible_target_ids = {target.id for target in visible_stored_targets}
    targets = [
        AgentLabTarget(
            **target.model_dump(),
            tool_count=(
                assignments_by_agent_id[target.agent_id].tool_count if target.agent_id in assignments_by_agent_id else 0
            ),
            is_available=target.agent_id in available_agent_ids,
        )
        for target in visible_stored_targets
    ]
    stored_lanes = _conversation_lanes(conversation, payload=payload)
    should_filter_legacy_targets = len(stored_targets) > _MAX_TARGETS
    visible_lanes = (
        [lane for lane in stored_lanes if lane.target_id in visible_target_ids]
        if should_filter_legacy_targets
        else stored_lanes
    )
    visible_messages = [
        message.model_copy(
            update={
                "lanes": (
                    [lane for lane in message.lanes if lane.target_id in visible_target_ids]
                    if should_filter_legacy_targets
                    else message.lanes
                ),
            }
        )
        for message in (messages or [])
    ]
    return AgentLabSession(
        id=conversation.id,
        title=conversation.title or _DEFAULT_AGENT_LAB_TITLE,
        created_at=_iso(conversation.created_at),
        updated_at=_iso(conversation.updated_at),
        targets=targets,
        lanes=visible_lanes,
        source_conversation_id=payload.get("source_conversation_id"),
        source_seed=(
            AgentLabSeedAudit.model_validate(payload["source_seed"])
            if isinstance(payload.get("source_seed"), dict)
            else None
        ),
        messages=visible_messages,
        messages_has_more=messages_has_more,
        read_only=any(target.agent_id not in available_agent_ids for target in stored_targets),
    )


async def _require_agent_lab_session(
    session_id: str,
    user_id: str,
    *,
    access_level: ConversationGrantAccessLevel = "viewer",
) -> ConversationData:
    await require_conversation_access(session_id, user_id, required_access_level=access_level)
    conversation = await ConversationService.get_conversation(session_id)
    if conversation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Agent Lab session '{session_id}' not found")
    if not is_agent_lab_session_conversation(conversation):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Conversation '{session_id}' is not an Agent Lab session",
        )
    return conversation


async def _session_messages(session_id: str) -> tuple[list[AgentLabMessage], bool]:
    parts = await ConversationService.get_conversation_parts(
        session_id,
        part_type="system_event",
        limit=_SESSION_MESSAGE_PART_LIMIT + 1,
    )
    visible_parts = parts[:_SESSION_MESSAGE_PART_LIMIT]
    has_more = len(parts) > _SESSION_MESSAGE_PART_LIMIT
    stored_messages: list[tuple[Any, list[AgentLabStoredMessageLane]]] = []
    for part in visible_parts:
        metadata = part.extra_metadata or {}
        if not isinstance(metadata, dict):
            continue
        if metadata.get(_AGENT_LAB_EVENT_KEY) != _AGENT_LAB_MESSAGE_EVENT:
            continue
        raw_lanes = metadata.get("lanes")
        lanes = (
            [AgentLabStoredMessageLane.model_validate(item) for item in raw_lanes]
            if isinstance(raw_lanes, list)
            else []
        )
        stored_messages.append((part, lanes))

    message_ids_by_conversation: dict[str, list[str]] = {}
    for _, lanes in stored_messages:
        for lane in lanes:
            if lane.observed:
                continue
            message_ids_by_conversation.setdefault(lane.conversation_id, []).append(lane.message_id)
    unique_message_ids_by_conversation = {
        conversation_id: tuple(dict.fromkeys(message_ids))
        for conversation_id, message_ids in message_ids_by_conversation.items()
    }
    run_groups = await asyncio.gather(
        *(
            ConversationService.list_runs(
                conversation_id,
                message_ids=message_ids,
                limit=len(message_ids),
            )
            for conversation_id, message_ids in unique_message_ids_by_conversation.items()
        )
    )
    runs_by_lane_message_id: dict[tuple[str, str], ConversationRunData] = {}
    for conversation_id, runs in zip(unique_message_ids_by_conversation, run_groups, strict=True):
        for run in runs:
            if run.message_id is not None:
                runs_by_lane_message_id.setdefault((conversation_id, run.message_id), run)

    messages: list[AgentLabMessage] = []
    for part, stored_lanes in stored_messages:
        metadata = part.extra_metadata
        lanes = []
        has_observed_lane = any(lane.observed for lane in stored_lanes)
        for lane in stored_lanes:
            run = runs_by_lane_message_id.get((lane.conversation_id, lane.message_id))
            lanes.append(
                AgentLabMessageLane(
                    **lane.model_dump(),
                    status=(
                        "completed"
                        if lane.observed
                        else run.status
                        if run is not None
                        else "idle"
                        if has_observed_lane
                        else "dispatch_pending"
                    ),
                    error_info=run.error_info if run is not None else None,
                )
            )
        messages.append(
            AgentLabMessage(
                id=str(metadata.get("message_id") or part.id),
                prompt=part.content or "",
                created_at=_iso(part.started_at or part.completed_at),
                lanes=lanes,
            )
        )
    return messages, has_more


async def _load_agent_lab_seed(
    request: AgentLabSeedRequest,
    current_user: AuthenticatedPrincipal,
) -> AgentLabSeed:
    await require_tenant_admin_principal(
        current_user,
        detail="Tenant admin permission required to test responses in Agent Lab.",
    )
    await require_conversation_access(
        request.source_conversation_id,
        current_user.user_id,
        required_access_level="viewer",
    )
    source_conversation = await ConversationService.get_conversation(request.source_conversation_id)
    if source_conversation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source conversation not found")
    if source_conversation.agent_id != request.source_agent_id:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Source agent does not match the conversation")

    assistant_part, user_part = await asyncio.gather(
        ConversationService.get_conversation_part(
            request.source_assistant_part_id,
            conversation_id=source_conversation.id,
        ),
        ConversationService.get_conversation_part(
            request.source_user_part_id,
            conversation_id=source_conversation.id,
        ),
    )
    if (
        assistant_part is None
        or assistant_part.part_type != AGENT_TEXT_PART_TYPE
        or assistant_part.parent_call_id is not None
        or assistant_part.status != "completed"
        or not isinstance(assistant_part.content, str)
        or not assistant_part.content.strip()
    ):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Source response is unavailable")
    if (
        user_part is None
        or user_part.part_type != "user"
        or user_part.seq >= assistant_part.seq
        or not isinstance(user_part.content, str)
        or not user_part.content.strip()
    ):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Source prompt is unavailable")
    if len(user_part.content) > _PROMPT_MAX_CHARS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Source prompt exceeds the {_PROMPT_MAX_CHARS}-character limit",
        )
    if len(assistant_part.content) > _OBSERVED_RESPONSE_MAX_CHARS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Source response exceeds the {_OBSERVED_RESPONSE_MAX_CHARS}-character limit",
        )

    nearest_user_part = await ConversationService.get_latest_root_user_part_before_seq(
        source_conversation.id,
        assistant_part.seq,
    )
    if nearest_user_part is None or nearest_user_part.id != user_part.id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Source prompt is not the response trigger",
        )

    source_runtime_defaults = None
    db = await get_database()
    get_agent = getattr(db, "get_agent", None)
    if get_agent is not None:
        source_agent = await get_agent(request.source_agent_id)
        if source_agent is not None:
            source_runtime_defaults = _runtime_defaults_from_agent_config(source_agent)

    return AgentLabSeed(
        source_conversation_id=source_conversation.id,
        source_assistant_part_id=assistant_part.id,
        source_user_part_id=user_part.id,
        source_agent_id=request.source_agent_id,
        prompt=user_part.content,
        response=assistant_part.content,
        source_runtime_defaults=source_runtime_defaults,
    )


async def _cleanup_agent_lab_conversations(conversation_ids: list[str]) -> None:
    for conversation_id in reversed(conversation_ids):
        try:
            if await ConversationService.get_conversation(conversation_id) is None:
                logger.info(
                    f"Skipping missing Agent Lab conversation during cleanup: {conversation_id}",
                    event="agent_lab_cleanup_missing",
                    data={"conversation_id": conversation_id},
                )
                continue
            await ConversationService.delete_conversation(conversation_id)
        except Exception as cleanup_error:  # noqa: BLE001 - best-effort cleanup must not mask the original failure.
            logger.warning(
                f"Failed to delete Agent Lab conversation during cleanup: {conversation_id}",
                event="agent_lab_cleanup_failed",
                data={
                    "conversation_id": conversation_id,
                    "error": str(cleanup_error),
                    "error_type": type(cleanup_error).__name__,
                },
            )


async def _create_agent_lab_child_conversation(
    *,
    user_id: str,
    title: str,
    session_id: str,
    target: AgentLabTarget,
) -> tuple[AgentLabTarget, ConversationData]:
    lane = await ConversationService.create_conversation(
        owner_user_id=user_id,
        title=f"{title} - {target.display_name}",
        agent_id=target.agent_id,
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        origin_id=f"{_LANE_ORIGIN_ID_PREFIX}:{uuid.uuid4().hex}",
        metadata={
            AGENT_LAB_METADATA_KEY: {
                AGENT_LAB_RECORD_TYPE_KEY: AGENT_LAB_CHILD_RECORD_TYPE,
                "session_id": session_id,
                "target": _stored_target_payload(target),
            }
        },
    )
    return target, lane


async def _create_seeded_agent_lab_message(
    *,
    session_id: str,
    lanes: list[AgentLabLane],
    targets: list[AgentLabTarget],
    seed: AgentLabSeed,
) -> AgentLabMessage:
    message_id = f"labmsg_{uuid.uuid4().hex}"
    source_target = next((target for target in targets if target.agent_id == seed.source_agent_id), None)
    if source_target is None:
        raise ValueError(f"Seed source agent '{seed.source_agent_id}' is not selected")
    source_target_id = source_target.id
    runtime_overrides_by_target_id = {target.id: target.runtime_overrides for target in targets}
    stored_lanes = [
        AgentLabStoredMessageLane(
            target_id=lane.target_id,
            conversation_id=lane.conversation_id,
            message_id=f"{message_id}_{index}",
            content=seed.response if lane.target_id == source_target_id else "",
            observed=lane.target_id == source_target_id,
            runtime_overrides=runtime_overrides_by_target_id.get(lane.target_id),
        )
        for index, lane in enumerate(lanes)
    ]
    return await _persist_agent_lab_message(
        session_id=session_id,
        message_id=message_id,
        prompt=seed.prompt,
        stored_lanes=stored_lanes,
    )


async def _require_configurable_agent_lab_session(
    session_id: str,
    user_id: str,
) -> tuple[ConversationData, dict[str, Any], list[Any]]:
    conversation = await _require_agent_lab_session(session_id, user_id, access_level="editor")
    await _require_writable_agent_lab_session(conversation)
    payload = _agent_lab_payload(conversation)
    message_parts = await ConversationService.get_conversation_parts(
        session_id,
        part_type="system_event",
        limit=_SESSION_MESSAGE_PART_LIMIT + 1,
    )
    message_parts = [
        part
        for part in message_parts
        if isinstance(part.extra_metadata, dict)
        and part.extra_metadata.get(_AGENT_LAB_EVENT_KEY) == _AGENT_LAB_MESSAGE_EVENT
    ]
    allowed_message_count = 1 if isinstance(payload.get("source_seed"), dict) else 0
    if len(message_parts) > allowed_message_count:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Agent Lab targets can only be changed before comparison prompts are sent",
        )
    return conversation, payload, message_parts


async def _require_writable_agent_lab_session(conversation: ConversationData) -> None:
    available_agent_ids = await _available_agent_lab_agent_ids()
    unavailable_targets = [
        target.display_name for target in _stored_targets(conversation) if target.agent_id not in available_agent_ids
    ]
    if unavailable_targets:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Agent Lab session is read-only because these targets are no longer available: "
                f"{', '.join(unavailable_targets)}"
            ),
        )


async def _require_writable_agent_lab_conversation(
    conversation: ConversationData,
    *,
    parent_conversation: ConversationData | None = None,
) -> None:
    """Apply the Agent Lab write policy to either a session or one of its lanes."""
    if is_agent_lab_session_conversation(conversation):
        await _require_writable_agent_lab_session(conversation)
        return

    session_id = agent_lab_child_session_id(conversation)
    if session_id is None:
        if getattr(conversation, "origin_type", None) == AGENT_LAB_ORIGIN_TYPE:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Conversation '{getattr(conversation, 'id', 'unknown')}' is not a valid Agent Lab record",
            )
        return
    parent = parent_conversation or await ConversationService.get_conversation(session_id)
    if parent is None or not is_agent_lab_session_conversation(parent):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Agent Lab parent session '{session_id}' is no longer available",
        )
    await _require_writable_agent_lab_session(parent)


def _stored_message_lanes(part: Any) -> list[AgentLabStoredMessageLane]:
    metadata = part.extra_metadata if isinstance(part.extra_metadata, dict) else {}
    raw_lanes = metadata.get("lanes")
    if not isinstance(raw_lanes, list):
        return []
    return [AgentLabStoredMessageLane.model_validate(item) for item in raw_lanes]


def _stored_message_id(part: Any) -> str:
    metadata = part.extra_metadata if isinstance(part.extra_metadata, dict) else {}
    message_id = metadata.get("message_id")
    return str(message_id or part.id)


async def _replace_seeded_message_lanes(
    message_parts: list[Any],
    lanes: list[AgentLabStoredMessageLane],
) -> None:
    if not message_parts:
        return
    part = message_parts[0]
    metadata = dict(part.extra_metadata) if isinstance(part.extra_metadata, dict) else {}
    metadata["lanes"] = [_stored_message_lane_payload(lane) for lane in lanes]
    await ConversationService.add_system_event_part(
        conversation_id=part.conversation_id,
        content=part.content or "",
        part_id=part.id,
        extra_metadata=metadata,
    )


def _target_with_next_slot_id(
    target: AgentLabTarget,
    existing_targets: list[AgentLabStoredTarget],
) -> AgentLabTarget:
    occurrence = sum(item.agent_id == target.agent_id for item in existing_targets) + 1
    if occurrence == 1:
        return target
    return target.model_copy(update={"id": f"{target.id}__agent_lab_slot_{occurrence}"})


def _seed_target_id(payload: dict[str, Any], targets: list[AgentLabStoredTarget]) -> str | None:
    source_seed = payload.get("source_seed")
    if not isinstance(source_seed, dict):
        return None
    source_agent_id = source_seed.get("source_agent_id")
    if not isinstance(source_agent_id, str):
        return None
    return next((target.id for target in targets if target.agent_id == source_agent_id), None)


def _target_change_metadata(
    conversation: ConversationData,
    targets: list[AgentLabStoredTarget],
    lanes: list[AgentLabLane],
) -> dict[str, Any]:
    payload = _agent_lab_payload(conversation)
    return {
        AGENT_LAB_METADATA_KEY: {
            **payload,
            "targets": [_stored_target_payload(target) for target in targets],
            "lanes": [lane.model_dump() for lane in lanes],
        }
    }


async def _agent_lab_session_response(conversation: ConversationData) -> AgentLabSession:
    targets = _stored_targets(conversation)
    db = await get_database()
    assignments_by_agent_id = await get_active_agent_tool_assignments(
        db,
        [target.agent_id for target in targets],
    )
    available_agent_ids = await _available_agent_lab_agent_ids()
    messages, messages_has_more = await _session_messages(conversation.id)
    return _conversation_to_session(
        conversation,
        assignments_by_agent_id,
        messages,
        messages_has_more=messages_has_more,
        available_agent_ids=available_agent_ids,
    )


async def _persist_agent_lab_message(
    *,
    session_id: str,
    message_id: str,
    prompt: str,
    stored_lanes: list[AgentLabStoredMessageLane],
) -> AgentLabMessage:
    has_observed_lane = any(lane.observed for lane in stored_lanes)
    await ConversationService.add_system_event_part(
        conversation_id=session_id,
        content=prompt,
        part_id=message_id,
        extra_metadata={
            _AGENT_LAB_EVENT_KEY: _AGENT_LAB_MESSAGE_EVENT,
            "message_id": message_id,
            "lanes": [_stored_message_lane_payload(lane) for lane in stored_lanes],
        },
    )
    return AgentLabMessage(
        id=message_id,
        prompt=prompt,
        created_at=_iso(datetime.now(timezone.utc)),
        lanes=[
            AgentLabMessageLane(
                **lane.model_dump(),
                status=("completed" if lane.observed else "idle" if has_observed_lane else "dispatch_pending"),
            )
            for lane in stored_lanes
        ],
    )


@router.get("/seed", response_model=AgentLabSeed)
async def get_agent_lab_seed(
    source_conversation_id: str = Query(...),
    source_assistant_part_id: str = Query(...),
    source_user_part_id: str = Query(...),
    source_agent_id: str = Query(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSeed:
    return await _load_agent_lab_seed(
        AgentLabSeedRequest(
            source_conversation_id=source_conversation_id,
            source_assistant_part_id=source_assistant_part_id,
            source_user_part_id=source_user_part_id,
            source_agent_id=source_agent_id,
        ),
        current_user,
    )


@router.get("/targets", response_model=AgentLabTargetListResponse)
async def list_agent_lab_targets(
    _current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabTargetListResponse:
    return AgentLabTargetListResponse(targets=await _agent_lab_targets())


@router.get("/sessions", response_model=AgentLabSessionListResponse)
async def list_agent_lab_sessions(
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> AgentLabSessionListResponse:
    session_metadata_filter = {AGENT_LAB_METADATA_KEY: {AGENT_LAB_RECORD_TYPE_KEY: AGENT_LAB_SESSION_RECORD_TYPE}}
    sessions, total = await asyncio.gather(
        ConversationService.list_conversations(
            user_id=current_user.user_id,
            limit=limit,
            offset=offset,
            origin_type=AGENT_LAB_ORIGIN_TYPE,
            metadata_contains=session_metadata_filter,
            viewer_user_id=current_user.user_id,
        ),
        ConversationService.count_conversations(
            user_id=current_user.user_id,
            origin_type=AGENT_LAB_ORIGIN_TYPE,
            metadata_contains=session_metadata_filter,
            viewer_user_id=current_user.user_id,
        ),
    )
    target_agent_ids = {target.agent_id for conversation in sessions for target in _stored_targets(conversation)}
    db = await get_database()
    assignments_by_agent_id = await get_active_agent_tool_assignments(db, target_agent_ids)
    available_agent_ids = await _available_agent_lab_agent_ids()
    return AgentLabSessionListResponse(
        sessions=[
            _conversation_to_session(
                conversation,
                assignments_by_agent_id,
                available_agent_ids=available_agent_ids,
            )
            for conversation in sessions
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post("/sessions", response_model=AgentLabSession, status_code=status.HTTP_201_CREATED)
async def create_agent_lab_session(
    request: AgentLabCreateSessionRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    targets = await _resolve_targets(request.target_ids)
    seed = await _load_agent_lab_seed(request.seed, current_user) if request.seed is not None else None
    if seed is not None and seed.source_agent_id not in {target.agent_id for target in targets}:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="The source agent must remain selected for a seeded experiment",
        )
    title = request.title or _DEFAULT_CONVERSATION_TITLE
    title_mode = _TITLE_MODE_MANUAL if request.title is not None else _TITLE_MODE_AUTO
    source_conversation_id = seed.source_conversation_id if seed is not None else None
    source_seed = (
        AgentLabSeedAudit(
            source_conversation_id=seed.source_conversation_id,
            source_assistant_part_id=seed.source_assistant_part_id,
            source_user_part_id=seed.source_user_part_id,
            source_agent_id=seed.source_agent_id,
            source_runtime_defaults=seed.source_runtime_defaults,
        )
        if seed is not None
        else None
    )
    lane_title = request.title or _DEFAULT_AGENT_LAB_TITLE
    main_agent = next((target for target in targets if target.kind == "agent"), None) or targets[0]
    session = await ConversationService.create_conversation(
        owner_user_id=current_user.user_id,
        title=title,
        agent_id=main_agent.agent_id,
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(
            targets=targets,
            lanes=[],
            title_mode=title_mode,
            source_conversation_id=source_conversation_id,
            source_seed=source_seed,
        ),
    )
    lanes: list[AgentLabLane] = []
    created_conversation_ids = [session.id]
    seeded_message: AgentLabMessage | None = None
    try:
        lane_results = await asyncio.gather(
            *(
                _create_agent_lab_child_conversation(
                    user_id=current_user.user_id,
                    title=lane_title,
                    session_id=session.id,
                    target=target,
                )
                for target in targets
            ),
            return_exceptions=True,
        )
        lane_error: BaseException | None = None
        for lane_result in lane_results:
            if isinstance(lane_result, BaseException):
                lane_error = lane_error or lane_result
                continue
            target, lane = lane_result
            created_conversation_ids.append(lane.id)
            lanes.append(AgentLabLane(target_id=target.id, conversation_id=lane.id))
        if lane_error:
            raise lane_error

        updated = await ConversationService.update_conversation(
            session.id,
            metadata=_agent_lab_metadata(
                targets=targets,
                lanes=lanes,
                title_mode=title_mode,
                source_conversation_id=source_conversation_id,
                source_seed=source_seed,
            ),
        )
        if updated is None:
            raise RuntimeError(f"Agent Lab session '{session.id}' was not updated")
        if seed is not None:
            seeded_message = await _create_seeded_agent_lab_message(
                session_id=updated.id,
                lanes=lanes,
                targets=targets,
                seed=seed,
            )
    except Exception:
        await _cleanup_agent_lab_conversations(created_conversation_ids)
        raise
    logger.info(
        f"Created Agent Lab session: {updated.id}",
        event="agent_lab_session_created",
        data={
            "session_id": updated.id,
            "user_id": current_user.user_id,
            "target_ids": [target.id for target in targets],
            "lane_count": len(lanes),
        },
    )
    db = await get_database()
    assignments_by_agent_id = await get_active_agent_tool_assignments(
        db,
        [target.agent_id for target in targets],
    )
    available_agent_ids = await _available_agent_lab_agent_ids()
    return _conversation_to_session(
        updated,
        assignments_by_agent_id,
        messages=[seeded_message] if seed is not None and seeded_message is not None else None,
        available_agent_ids=available_agent_ids,
    )


@router.post("/sessions/{session_id}/targets", response_model=AgentLabSession)
async def add_agent_lab_target(
    request: AgentLabTargetMutationRequest,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    conversation, payload, message_parts = await _require_configurable_agent_lab_session(
        session_id,
        current_user.user_id,
    )
    targets = _stored_targets(conversation)
    if len(targets) >= _MAX_TARGETS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Agent Lab sessions cannot contain more than {_MAX_TARGETS} targets",
        )

    target = _target_with_next_slot_id((await _resolve_targets([request.target_id]))[0], targets)
    lane_target, child_conversation = await _create_agent_lab_child_conversation(
        user_id=current_user.user_id,
        title=conversation.title or _DEFAULT_AGENT_LAB_TITLE,
        session_id=session_id,
        target=target,
    )
    lanes = _conversation_lanes(conversation)
    next_lanes = [*lanes, AgentLabLane(target_id=lane_target.id, conversation_id=child_conversation.id)]
    next_targets = [*targets, lane_target]
    original_metadata = conversation.metadata
    has_seed_message = isinstance(payload.get("source_seed"), dict)
    original_seed_lanes = _stored_message_lanes(message_parts[0]) if has_seed_message and message_parts else None
    try:
        updated = await ConversationService.update_conversation(
            session_id,
            metadata=_target_change_metadata(conversation, next_targets, next_lanes),
        )
        if updated is None:
            raise RuntimeError(f"Agent Lab session '{session_id}' was not updated")
        if has_seed_message and message_parts:
            stored_lanes = _stored_message_lanes(message_parts[0])
            stored_lanes.append(
                AgentLabStoredMessageLane(
                    target_id=lane_target.id,
                    conversation_id=child_conversation.id,
                    message_id=f"{_stored_message_id(message_parts[0])}_{len(stored_lanes)}",
                )
            )
            await _replace_seeded_message_lanes(message_parts, stored_lanes)
    except Exception:
        await ConversationService.update_conversation(
            session_id,
            metadata={AGENT_LAB_METADATA_KEY: original_metadata.get(AGENT_LAB_METADATA_KEY, {})},
        )
        if original_seed_lanes is not None:
            await _replace_seeded_message_lanes(message_parts, original_seed_lanes)
        await _cleanup_agent_lab_conversations([child_conversation.id])
        raise

    logger.info(
        f"Added Agent Lab target: {session_id}/{lane_target.id}",
        event="agent_lab_target_added",
        data={"session_id": session_id, "target_id": lane_target.id, "user_id": current_user.user_id},
    )
    return await _agent_lab_session_response(updated)


@router.patch("/sessions/{session_id}/targets/{target_id}", response_model=AgentLabSession)
async def replace_agent_lab_target(
    request: AgentLabTargetMutationRequest,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    target_id: str = Path(..., description="Agent Lab target slot ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    conversation, payload, message_parts = await _require_configurable_agent_lab_session(
        session_id,
        current_user.user_id,
    )
    targets = _stored_targets(conversation)
    target_index = next((index for index, target in enumerate(targets) if target.id == target_id), None)
    if target_index is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent Lab target '{target_id}' not found in session '{session_id}'",
        )
    if _seed_target_id(payload, targets) == target_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The original Agent Lab response is read-only",
        )

    current_target = targets[target_index]
    requested_target = (await _resolve_targets([request.target_id]))[0]
    next_target = requested_target.model_copy(
        update={
            "id": current_target.id,
            "runtime_overrides": (
                current_target.runtime_overrides if current_target.agent_id == requested_target.agent_id else None
            ),
        }
    )
    lanes = _conversation_lanes(conversation)
    lane = next((lane for lane in lanes if lane.target_id == target_id), None)
    if lane is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Agent Lab target '{target_id}' has no child lane",
        )

    next_targets = [*targets]
    next_targets[target_index] = next_target
    original_metadata = conversation.metadata
    original_child_metadata = None
    child_conversation = await ConversationService.get_conversation(lane.conversation_id)
    if child_conversation is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Agent Lab target '{target_id}' child lane is unavailable",
        )
    original_child_metadata = child_conversation.metadata
    original_seed_lanes = _stored_message_lanes(message_parts[0]) if message_parts else None
    try:
        await ConversationService.update_conversation(
            lane.conversation_id,
            agent_id=next_target.agent_id,
            metadata={
                AGENT_LAB_METADATA_KEY: {
                    AGENT_LAB_RECORD_TYPE_KEY: AGENT_LAB_CHILD_RECORD_TYPE,
                    "session_id": session_id,
                    "target": _stored_target_payload(next_target),
                }
            },
        )
        updated = await ConversationService.update_conversation(
            session_id,
            metadata=_target_change_metadata(conversation, next_targets, lanes),
        )
        if updated is None:
            raise RuntimeError(f"Agent Lab session '{session_id}' was not updated")
        if message_parts:
            stored_lanes = [
                stored_lane.model_copy(
                    update={
                        "runtime_overrides": next_target.runtime_overrides,
                    }
                )
                if stored_lane.target_id == target_id
                else stored_lane
                for stored_lane in _stored_message_lanes(message_parts[0])
            ]
            await _replace_seeded_message_lanes(message_parts, stored_lanes)
    except Exception:
        await ConversationService.update_conversation(
            session_id,
            metadata={AGENT_LAB_METADATA_KEY: original_metadata.get(AGENT_LAB_METADATA_KEY, {})},
        )
        if original_child_metadata is not None:
            await ConversationService.update_conversation(
                lane.conversation_id,
                agent_id=child_conversation.agent_id,
                metadata={AGENT_LAB_METADATA_KEY: original_child_metadata.get(AGENT_LAB_METADATA_KEY, {})},
            )
        if original_seed_lanes is not None:
            await _replace_seeded_message_lanes(message_parts, original_seed_lanes)
        raise

    logger.info(
        f"Replaced Agent Lab target: {session_id}/{target_id}",
        event="agent_lab_target_replaced",
        data={
            "session_id": session_id,
            "target_id": target_id,
            "agent_id": next_target.agent_id,
            "user_id": current_user.user_id,
        },
    )
    return await _agent_lab_session_response(updated)


@router.delete("/sessions/{session_id}/targets/{target_id}", response_model=AgentLabSession)
async def remove_agent_lab_target(
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    target_id: str = Path(..., description="Agent Lab target slot ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    conversation, payload, message_parts = await _require_configurable_agent_lab_session(
        session_id,
        current_user.user_id,
    )
    targets = _stored_targets(conversation)
    if len(targets) <= _MIN_TARGETS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Agent Lab sessions must contain at least {_MIN_TARGETS} target",
        )
    target_index = next((index for index, target in enumerate(targets) if target.id == target_id), None)
    if target_index is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent Lab target '{target_id}' not found in session '{session_id}'",
        )
    if _seed_target_id(payload, targets) == target_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The original Agent Lab response is read-only",
        )
    lanes = _conversation_lanes(conversation)
    lane = next((lane for lane in lanes if lane.target_id == target_id), None)
    if lane is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Agent Lab target '{target_id}' has no child lane",
        )
    next_targets = [target for target in targets if target.id != target_id]
    next_lanes = [lane_item for lane_item in lanes if lane_item.target_id != target_id]
    original_metadata = conversation.metadata
    original_seed_lanes = _stored_message_lanes(message_parts[0]) if message_parts else None
    try:
        updated = await ConversationService.update_conversation(
            session_id,
            metadata=_target_change_metadata(conversation, next_targets, next_lanes),
        )
        if updated is None:
            raise RuntimeError(f"Agent Lab session '{session_id}' was not updated")
        if message_parts:
            stored_lanes = [
                stored_lane
                for stored_lane in _stored_message_lanes(message_parts[0])
                if stored_lane.target_id != target_id
            ]
            await _replace_seeded_message_lanes(
                message_parts,
                stored_lanes,
            )
        deleted = await ConversationService.delete_conversation(lane.conversation_id)
        if not deleted:
            raise RuntimeError(f"Agent Lab target lane '{lane.conversation_id}' was not deleted")
    except Exception:
        await ConversationService.update_conversation(
            session_id,
            metadata={AGENT_LAB_METADATA_KEY: original_metadata.get(AGENT_LAB_METADATA_KEY, {})},
        )
        if original_seed_lanes is not None:
            await _replace_seeded_message_lanes(message_parts, original_seed_lanes)
        raise

    logger.info(
        f"Removed Agent Lab target: {session_id}/{target_id}",
        event="agent_lab_target_removed",
        data={"session_id": session_id, "target_id": target_id, "user_id": current_user.user_id},
    )
    return await _agent_lab_session_response(updated)


@router.get("/sessions/{session_id}", response_model=AgentLabSession)
async def get_agent_lab_session(
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    conversation = await _require_agent_lab_session(session_id, current_user.user_id)
    messages, messages_has_more = await _session_messages(session_id)
    db = await get_database()
    assignments_by_agent_id = await get_active_agent_tool_assignments(
        db,
        [target.agent_id for target in _stored_targets(conversation)],
    )
    available_agent_ids = await _available_agent_lab_agent_ids()
    return _conversation_to_session(
        conversation,
        assignments_by_agent_id,
        messages,
        messages_has_more=messages_has_more,
        available_agent_ids=available_agent_ids,
    )


@router.patch(
    "/sessions/{session_id}/targets/{target_id}/overrides",
    response_model=AgentLabSession,
)
async def update_agent_lab_target_overrides(
    request: AgentLabUpdateTargetOverridesRequest,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    target_id: str = Path(..., description="Agent Lab target ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    conversation = await _require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
    await _require_writable_agent_lab_session(conversation)
    payload = _agent_lab_payload(conversation)
    updated_targets: list[AgentLabStoredTarget] = []
    matched_target = False
    for target in _stored_targets(conversation, payload=payload):
        if target.id == target_id:
            if request.runtime_overrides is not None and request.runtime_overrides.top_p is not None:
                requested_model = request.runtime_overrides.model
                if requested_model is None:
                    db = await get_database()
                    agent = await db.get_agent(target.agent_id)
                    if agent is None:
                        raise HTTPException(
                            status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"Agent Lab target agent '{target.agent_id}' no longer exists",
                        )
                    configured_model = agent.llm_config.get("model")
                    if not isinstance(configured_model, str):
                        raise HTTPException(
                            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail=f"Agent Lab target '{target_id}' has no configured model",
                        )
                    requested_model = configured_model
                try:
                    resolved_model = await resolve_tenant_model(
                        getattr(current_user, "tenant_name", None),
                        requested_model,
                        allow_fallback=request.runtime_overrides.model is None,
                    )
                except TenantModelPolicyError as exc:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail=str(exc),
                    ) from exc
                if not supports_top_p(resolved_model.model):
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail=f"Model '{resolved_model.model}' does not support Top P overrides",
                    )
            target = target.model_copy(update={"runtime_overrides": request.runtime_overrides})
            matched_target = True
        updated_targets.append(target)
    if not matched_target:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent Lab target '{target_id}' not found in session '{session_id}'",
        )

    updated = await ConversationService.update_conversation(
        session_id,
        metadata={
            **conversation.metadata,
            AGENT_LAB_METADATA_KEY: {
                **payload,
                "targets": [_stored_target_payload(target) for target in updated_targets],
            },
        },
    )
    if updated is None:
        raise RuntimeError(f"Agent Lab session '{session_id}' was not updated")
    return await _agent_lab_session_response(updated)


@router.post("/sessions/{session_id}/messages", response_model=AgentLabCreateMessageResponse)
async def create_agent_lab_message(
    request: AgentLabCreateMessageRequest,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabCreateMessageResponse:
    conversation = await _require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
    await _require_writable_agent_lab_session(conversation)
    targets = _stored_targets(conversation)
    if len(targets) > _MAX_TARGETS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Agent Lab sessions cannot run more than {_MAX_TARGETS} targets; start a new experiment",
        )
    lanes = _conversation_lanes(conversation)
    selected_lanes = lanes
    if not selected_lanes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Agent Lab message must select at least one configured run",
        )

    message_id = f"labmsg_{uuid.uuid4().hex}"
    runtime_overrides_by_target_id = {target.id: target.runtime_overrides for target in targets}
    stored_lane_messages = [
        AgentLabStoredMessageLane(
            target_id=lane.target_id,
            conversation_id=lane.conversation_id,
            message_id=f"{message_id}_{index}",
            runtime_overrides=runtime_overrides_by_target_id.get(lane.target_id),
        )
        for index, lane in enumerate(selected_lanes)
    ]
    message = await _persist_agent_lab_message(
        session_id=session_id,
        message_id=message_id,
        prompt=request.message,
        stored_lanes=stored_lane_messages,
    )
    await _schedule_agent_lab_title_generation(conversation, request.message, user_id=current_user.user_id)
    logger.info(
        f"Created Agent Lab message: {message_id}",
        event="agent_lab_message_created",
        data={
            "session_id": session_id,
            "message_id": message_id,
            "user_id": current_user.user_id,
            "lane_count": len(stored_lane_messages),
        },
    )
    return AgentLabCreateMessageResponse(message=message)


@router.patch(
    "/sessions/{session_id}/messages/{message_id}/lanes/{target_id}",
    response_model=AgentLabUpdateMessageLaneResponse,
)
async def update_agent_lab_message_lane(
    request: AgentLabUpdateMessageLaneRequest,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    message_id: str = Path(..., description="Agent Lab message ID"),
    target_id: str = Path(..., description="Agent Lab target ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabUpdateMessageLaneResponse:
    conversation = await _require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
    await _require_writable_agent_lab_session(conversation)
    part = await ConversationService.get_conversation_part(message_id, conversation_id=session_id)
    if part is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Agent Lab message '{message_id}' not found")

    metadata = part.extra_metadata if isinstance(part.extra_metadata, dict) else {}
    if metadata.get(_AGENT_LAB_EVENT_KEY) != _AGENT_LAB_MESSAGE_EVENT:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Agent Lab message '{message_id}' not found")

    raw_lanes = metadata.get("lanes")
    lanes = (
        [AgentLabStoredMessageLane.model_validate(item) for item in raw_lanes] if isinstance(raw_lanes, list) else []
    )
    updated_lanes: list[AgentLabStoredMessageLane] = []
    updated_lane: AgentLabStoredMessageLane | None = None
    for lane in lanes:
        if lane.target_id != target_id:
            if request.recommended is True and lane.recommended:
                updated_lanes.append(lane.model_copy(update={"recommended": False, "recommended_reason": None}))
            else:
                updated_lanes.append(lane)
            continue
        if request.recommended is None:
            next_recommended = lane.recommended
            next_recommended_reason = lane.recommended_reason
        else:
            next_recommended = request.recommended
            next_recommended_reason = request.recommended_reason if request.recommended else None
        if lane.observed and request.message_id != lane.message_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The original Agent Lab response content is read-only",
            )
        updated_lane = lane.model_copy(
            update={
                "message_id": lane.message_id if lane.observed else request.message_id,
                "recommended": next_recommended,
                "recommended_reason": next_recommended_reason,
            }
        )
        updated_lanes.append(updated_lane)

    if updated_lane is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent Lab lane '{target_id}' not found for message '{message_id}'",
        )

    stored_message_id = metadata.get("message_id")
    if not isinstance(stored_message_id, str) or not stored_message_id:
        stored_message_id = part.id

    await ConversationService.add_system_event_part(
        conversation_id=session_id,
        content=part.content or "",
        part_id=message_id,
        extra_metadata={
            **metadata,
            "message_id": stored_message_id,
            "lanes": [_stored_message_lane_payload(lane) for lane in updated_lanes],
        },
    )
    logger.info(
        f"Updated Agent Lab message lane: {message_id}/{target_id}",
        event="agent_lab_message_lane_updated",
        data={
            "session_id": session_id,
            "message_id": message_id,
            "target_id": target_id,
            "lane_message_id": request.message_id,
            "recommended": updated_lane.recommended,
            "recommended_reason_present": updated_lane.recommended_reason is not None,
            "recommended_reason_characters": len(updated_lane.recommended_reason or ""),
            "user_id": current_user.user_id,
        },
    )
    return AgentLabUpdateMessageLaneResponse(lane=updated_lane)
