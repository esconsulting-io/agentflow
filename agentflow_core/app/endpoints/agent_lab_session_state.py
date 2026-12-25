"""Agent Lab candidates, session views and session mutation helpers."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any, Literal, cast
import uuid

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from agentflow_core.agent_catalog.access import agent_is_accessible
from agentflow_core.agent_lab.conversations import (
    AGENT_LAB_CANDIDATE_ID_KEY,
    AGENT_LAB_CANDIDATES_KEY,
    AGENT_LAB_EXPERIMENT_ID_KEY,
    AGENT_LAB_METADATA_KEY,
    is_agent_lab_session_conversation,
)
from agentflow_core.agent_lab.tool_behavior import stored_tool_behavior
from agentflow_core.agents.conversation_system_prompts import get_system_prompt_uses
from agentflow_core.app import agent_lab_sessions
from agentflow_core.app.agent_lab.agent_lab_candidate_writes import (
    AgentLabCandidateConflict,
    AgentLabCandidateLocked,
    commit_candidate_change,
)
from agentflow_core.app.agent_lab.agent_lab_reads import (
    get_agent_lab_run_states,
    is_agent_lab_candidate,
    load_agent_lab_candidate_data,
)
from agentflow_core.app.agent_lab_sessions import (
    AgentLabExperimentCandidate,
    AgentLabStoredCandidate,
    AgentLabStoredMessageResponse,
)
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.app.conversations.conversation_title_generation import (
    generate_title_background,
    log_title_generation_error,
)
from agentflow_core.app.endpoints.agent_lab_models import (
    AGENT_LAB_PROMPT_MAX_CHARS,
    AGENT_LAB_SESSION_MESSAGE_PART_LIMIT,
    AgentLabCreatedAgent,
    AgentLabSeedAudit,
)
from agentflow_core.app.endpoints.agent_lab_promotion_receipts import promotion_receipt_fields
from agentflow_core.app.endpoints.agent_lab_seed import (
    AgentLabSeed,
    AgentLabSeedRequest,
    agent_runtime_values,
)
from agentflow_core.app.endpoints.attachments import AttachmentFileMetadataResponse
from agentflow_core.app.endpoints.shared import AgentRuntimeOverrides, _validate_attachment_id_list
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.database import conversation_title_store
from agentflow_core.database.agent_lab_rows import list_lab_created_agents
from agentflow_core.database.base import (
    AGENT_LAB_ORIGIN_TYPE,
    ConversationData,
    ConversationGrantAccessLevel,
    ConversationRunStatus,
)
from agentflow_core.database.connection import tenant_session_scope
from agentflow_core.database.session import DbSession
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.agent_lab_source_change import AgentLabSourceChangeReceipt
from agentflow_core.evals.evaluation_lab import EvaluationLabRunReference, EvaluationLabSource
from agentflow_core.evals.tool_behavior import ToolBehavior
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.agent_lab_recommendations import (
    AgentLabAutoState,
    AgentLabProposal,
)
from agentflow_core.models.agent_models import AGENT_TOOL_COUNT_DESCRIPTION, AgentConfig
from agentflow_core.models.candidate_config_overrides import CandidateConfigOverrides
from agentflow_core.models.legacy_paging import DeprecatedOffset
from agentflow_core.models.system_prompt_provenance import SystemPromptUse
from agentflow_core.models.tool_data import ToolData
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_context import BudgetContext
from agentflow_core.security.redaction import redact_text
from agentflow_core.tool_catalog import SYSTEM_TOOL_SOURCE
from agentflow_core.tools.argument_locks import configured_locked_arguments
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.tool_service import tool_runtime_from_data
from agentflow_core.utils.async_tasks import fire_and_forget
from agentflow_core.utils.display_name import resolve_agent_display_name
from agentflow_core.utils.icon_resolver import get_icon_metadata
from agentflow_core.utils.validation import require_exact_str
from agentflow_core.workers.agent_lab_recommendations import agent_lab_auto_state

logger = get_logger()

_MIN_CANDIDATES = 1
_MAX_CANDIDATES = 6
_TITLE_MAX_CHARS = 120
_CANDIDATE_ORIGIN_ID_PREFIX = AGENT_LAB_METADATA_KEY
_DEFAULT_AGENT_LAB_TITLE = "Agent Lab"
_DEFAULT_CONVERSATION_TITLE = "New Conversation"
_TITLE_MODE_AUTO = "auto"
_TITLE_MODE_MANUAL = "manual"


def _runtime_defaults_from_agent_config(agent: AgentConfig) -> AgentRuntimeOverrides:
    """Snapshot the runtime settings that Agent Lab can vary per candidate."""
    return AgentRuntimeOverrides.model_validate(agent_runtime_values(agent))


class AgentLabCandidate(AgentLabStoredCandidate):
    tool_count: int = Field(description=AGENT_TOOL_COUNT_DESCRIPTION)
    is_available: bool = True
    unavailable_reason: str | None = None


class AgentLabSessionCandidate(AgentLabCandidate):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str


class AgentLabMessageResponse(AgentLabStoredMessageResponse):
    system_prompt_provenance: list[SystemPromptUse] = Field(default_factory=list)
    status: ConversationRunStatus | Literal["idle", "dispatch_pending"] | None = None
    error_info: dict[str, Any] | None = None


class AgentLabMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    request_id: str | None = None
    prompt: str
    created_at: str
    responses: list[AgentLabMessageResponse]
    attachments: list[AttachmentFileMetadataResponse] = Field(default_factory=list)
    tool_behavior: ToolBehavior | None = None


class AgentLabMessagePage(BaseModel):
    messages: list[AgentLabMessage]
    next_before_seq: int | None


class AgentLabSession(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    title: str
    created_at: str
    updated_at: str
    candidates: list[AgentLabSessionCandidate]
    read_only: bool = False
    tool_behavior: ToolBehavior | None = None
    source_conversation_id: str | None = None
    source_seed: AgentLabSeedAudit | None = None
    evaluation_source: EvaluationLabSource | None = None
    evaluation_runs: list[EvaluationLabRunReference] = Field(default_factory=list)
    created_agents: list[AgentLabCreatedAgent] = Field(default_factory=list)
    source_changes: list[AgentLabSourceChangeReceipt] = Field(default_factory=list)
    execution_issues: list[str] = Field(default_factory=list)
    messages: list[AgentLabMessage] = Field(default_factory=list)
    messages_has_more: bool = False
    messages_before_seq: int | None = None
    auto: AgentLabAutoState = Field(default_factory=AgentLabAutoState)


class AgentLabCandidateListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidates: list[AgentLabCandidate]


class AgentLabSessionListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sessions: list[AgentLabSession]
    total: int
    limit: int
    offset: DeprecatedOffset = 0
    next_cursor: str | None = None


class AgentLabSessionPageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[AgentLabSession]
    next_cursor: str | None
    total: int


def _client_tool_behavior(value: ToolBehavior | None) -> ToolBehavior | None:
    if value is not None and value.mode == "recorded":
        raise ValueError("Recorded tool behavior is read from the seeded conversation, not supplied by a request")
    return value


class AgentLabCreateSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=_TITLE_MAX_CHARS)
    candidate_ids: list[str]
    seed: AgentLabSeedRequest | None = None
    tool_behavior: ToolBehavior | None = None

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return require_exact_str(value, "title", max_chars=_TITLE_MAX_CHARS)

    @field_validator("tool_behavior")
    @classmethod
    def validate_tool_behavior(cls, value: ToolBehavior | None) -> ToolBehavior | None:
        return _client_tool_behavior(value)

    @field_validator("candidate_ids")
    @classmethod
    def validate_candidate_ids(cls, value: list[str]) -> list[str]:
        if not isinstance(value, list):
            raise ValueError("candidate_ids must be a list")
        return [require_exact_str(item, "candidate_ids item") for item in value]

    @model_validator(mode="after")
    def validate_candidate_count(self) -> AgentLabCreateSessionRequest:
        if len(self.candidate_ids) < _MIN_CANDIDATES:
            raise ValueError(f"candidate_ids must contain at least {_MIN_CANDIDATES} candidate")
        if len(self.candidate_ids) > _MAX_CANDIDATES:
            raise ValueError(f"candidate_ids cannot contain more than {_MAX_CANDIDATES} candidates")
        return self


class AgentLabCandidateMutationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_id: str

    @field_validator("candidate_id")
    @classmethod
    def validate_candidate_id(cls, value: str) -> str:
        return require_exact_str(value, "candidate_id")


class AgentLabCreateMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(default="", max_length=AGENT_LAB_PROMPT_MAX_CHARS)
    attachment_ids: list[str] | None = None
    request_id: str | None = None
    tool_behavior: ToolBehavior | None = None

    @field_validator("request_id")
    @classmethod
    def validate_request_id(cls, value: str | None) -> str | None:
        if value is not None and str(uuid.UUID(value)) != value:
            raise ValueError("request_id must be a canonical UUID")
        return value

    @field_validator("attachment_ids")
    @classmethod
    def validate_attachment_ids(cls, value: list[str] | None) -> list[str] | None:
        return _validate_attachment_id_list(value)

    @field_validator("tool_behavior")
    @classmethod
    def validate_tool_behavior(cls, value: ToolBehavior | None) -> ToolBehavior | None:
        return _client_tool_behavior(value)

    @field_validator("message")
    @classmethod
    def validate_message(cls, value: str) -> str:
        return require_exact_str(value, "message", max_chars=AGENT_LAB_PROMPT_MAX_CHARS) if value else value

    @model_validator(mode="after")
    def require_content(self) -> AgentLabCreateMessageRequest:
        if not self.message and not self.attachment_ids:
            raise ValueError("A message or attachments are required")
        return self


class AgentLabCreateMessageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: AgentLabMessage


def _stored_message_response_payload(response: AgentLabStoredMessageResponse) -> dict[str, Any]:
    # Review fields are part of the persisted response, including an unset recommendation reason.
    omitted = set()
    if not response.content:
        omitted.add("content")
    if not response.observed:
        omitted.add("observed")
    return {
        **response.model_dump(exclude_none=True, exclude=omitted),
        "recommended_reason": response.recommended_reason,
    }


def _agent_lab_tool_definition(tool: ToolData) -> dict[str, Any]:
    """An assigned tool's schema as the agent receives it: without its fixed and system-value arguments."""
    try:
        runtime_tool = (
            tool_registry.get_tool(tool.name) if tool.source == SYSTEM_TOOL_SOURCE else tool_runtime_from_data(tool)
        )
    except (ValueError, TypeError) as exc:
        raise ApiError(
            409,
            ErrorCode.TOOL_UNAVAILABLE,
            f"Assigned tool '{tool.name}' cannot be loaded: {redact_text(str(exc), max_chars=500)}",
        ) from exc
    if runtime_tool is None:
        raise ApiError(
            409, ErrorCode.TOOL_UNAVAILABLE, f"The definition for assigned tool '{tool.name}' is unavailable"
        )
    definition = runtime_tool.get_tool_definition()
    hidden = configured_locked_arguments(runtime_tool, tool.configuration)
    if not hidden:
        return definition
    return {
        **definition,
        "function": {
            **definition["function"],
            "parameters": runtime_tool.parameters_schema_without(frozenset(hidden)),
        },
    }


def _iso(value: datetime | None) -> str:
    if value is None:
        raise ApiError(409, ErrorCode.AGENT_LAB_RECORD_INVALID, "The stored Lab record has no timestamp")
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc).isoformat()
    return value.astimezone(timezone.utc).isoformat()


def _agent_lab_metadata(
    *,
    candidates: Sequence[AgentLabStoredCandidate],
    title_mode: str,
    source_conversation_id: str | None = None,
    source_seed: AgentLabSeedAudit | None = None,
    auto: AgentLabAutoState | None = None,
    evaluation_source: EvaluationLabSource | None = None,
    tool_behavior: ToolBehavior | None = None,
    source_execution_issues: list[str] | None = None,
) -> dict[str, Any]:
    payload = {
        AGENT_LAB_METADATA_KEY: {
            AGENT_LAB_CANDIDATES_KEY: [_stored_candidate_payload(candidate) for candidate in candidates],
            "title_mode": title_mode,
            "auto": (auto or AgentLabAutoState()).model_dump(exclude_none=True),
        }
    }
    if source_conversation_id is not None:
        payload[AGENT_LAB_METADATA_KEY]["source_conversation_id"] = source_conversation_id
    if source_seed is not None:
        payload[AGENT_LAB_METADATA_KEY]["source_seed"] = source_seed.model_dump(exclude_none=True)
    if evaluation_source is not None:
        payload[AGENT_LAB_METADATA_KEY]["evaluation_source"] = evaluation_source.model_dump(mode="json")
    if source_execution_issues is not None:
        payload[AGENT_LAB_METADATA_KEY]["source_execution_issues"] = source_execution_issues
    if tool_behavior is not None:
        payload[AGENT_LAB_METADATA_KEY]["tool_behavior"] = tool_behavior.model_dump(mode="json")
    return payload


def _stored_candidate_payload(
    candidate: AgentLabStoredCandidate,
) -> dict[str, Any]:
    return candidate.model_dump(exclude={"tool_count", "is_available", "unavailable_reason"}, exclude_none=True)


def _conversation_title(conversation: ConversationData) -> str:
    return conversation.title if isinstance(conversation.title, str) else ""


def _agent_lab_should_auto_title(conversation: ConversationData) -> bool:
    payload = agent_lab_sessions.agent_lab_payload(conversation)
    title_mode = payload.get("title_mode")
    if title_mode == _TITLE_MODE_MANUAL:
        return False

    return _conversation_title(conversation).strip() in {_DEFAULT_CONVERSATION_TITLE, _DEFAULT_AGENT_LAB_TITLE}


def _agent_lab_list_title(conversation: ConversationData, first_prompt: str | None) -> str:
    """Use a persisted first prompt to identify an auto-titled lab in lists."""
    title = _conversation_title(conversation).strip()
    payload = agent_lab_sessions.agent_lab_payload(conversation)
    if payload.get("title_mode") == _TITLE_MODE_MANUAL:
        return title or _DEFAULT_AGENT_LAB_TITLE
    if title and title not in {_DEFAULT_CONVERSATION_TITLE, _DEFAULT_AGENT_LAB_TITLE, "Compare agents"}:
        return title

    prompt = " ".join(first_prompt.split()) if isinstance(first_prompt, str) else ""
    if prompt:
        return prompt[:_TITLE_MAX_CHARS].rstrip()
    return title or _DEFAULT_AGENT_LAB_TITLE


async def _schedule_agent_lab_title_generation(
    conversation: ConversationData,
    seed_message: str,
    *,
    user_id: str,
    budget_context: BudgetContext | None,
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
            if not await conversation_title_store.reset_auto_title(conversation.id):
                return
        except Exception:  # noqa: BLE001 - title setup must not fail the persisted chat turn.
            logger.warning(
                "Conversation title generation failed",
                event="conversation_title_generation_failed",
                data={"conversation_id": conversation.id, "surface": "agent_lab", "user_id": user_id},
                exc_info=True,
            )
            return

    fire_and_forget(
        generate_title_background(conversation.id, seed_message, budget_context=budget_context),
        description="generate conversation title",
        on_error=on_error,
    )


def _candidate_from_agent_config(
    agent: AgentConfig,
    tool_count: int,
    *,
    agent_id: str,
    kind: Literal["agent", "sub_agent"],
    parent_agent_id: str | None = None,
    tenant_override: str | None = None,
) -> AgentLabCandidate:
    icon_metadata = get_icon_metadata(agent.icon)
    try:
        defaults = _runtime_defaults_from_agent_config(agent)
    except ValidationError:
        defaults = None
    return AgentLabCandidate(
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
        icon_display=icon_metadata.get("display"),
        icon_color=agent.icon_color,
        tool_count=tool_count,
        runtime_defaults=defaults,
        is_available=defaults is not None,
        unavailable_reason=None if defaults is not None else f"Agent '{agent_id}' has invalid runtime settings for Lab",
    )


async def _agent_lab_candidates(principal: AuthenticatedPrincipal) -> list[AgentLabCandidate]:
    """Every agent ``principal`` can see that runs on its own: a top-level agent, whoever created it, or a sub-agent;
    internal code sub-agents that no parent delegates to are not candidates."""
    data = await load_agent_lab_candidate_data()
    agents = data.agents
    overrides = data.display_names
    parent_ids_by_child = data.parent_ids
    internal_system_sub_agent_names = agent_lab_sessions.internal_system_sub_agent_names()
    assignments_by_agent_id = data.tool_counts

    candidates: list[AgentLabCandidate] = []
    seen_agent_ids: set[str] = set()
    for agent in agents:
        if not agent.id or agent.id in seen_agent_ids:
            continue
        parent_agent_id = parent_ids_by_child.get(agent.id)
        if not agent_is_accessible(agent.name, principal) or not is_agent_lab_candidate(
            is_system_agent=agent.is_system_agent,
            name=agent.name,
            has_parent=parent_agent_id is not None,
            internal_system_names=internal_system_sub_agent_names,
        ):
            continue
        candidates.append(
            _candidate_from_agent_config(
                agent,
                assignments_by_agent_id[agent.id],
                agent_id=agent.id,
                kind="sub_agent" if parent_agent_id else "agent",
                parent_agent_id=parent_agent_id,
                tenant_override=overrides.get(agent.name),
            )
        )
        seen_agent_ids.add(agent.id)
    return candidates


async def _resolve_candidates(candidate_ids: list[str], principal: AuthenticatedPrincipal) -> list[AgentLabCandidate]:
    candidates_by_id = {candidate.id: candidate for candidate in await _agent_lab_candidates(principal)}
    missing = [candidate_id for candidate_id in candidate_ids if candidate_id not in candidates_by_id]
    if missing:
        raise ApiError(400, ErrorCode.AGENT_LAB_CANDIDATE_NOT_FOUND, f"Unknown Agent Lab candidates: {missing}")
    resolved: list[AgentLabCandidate] = []
    for candidate_id in candidate_ids:
        selected = candidates_by_id[candidate_id]
        if selected.unavailable_reason is not None:
            raise ApiError(409, ErrorCode.AGENT_LAB_CANDIDATE_UNAVAILABLE, selected.unavailable_reason)
        candidate = _candidate_with_next_slot_id(selected, resolved)
        resolved.append(candidate)
    return resolved


def _conversation_to_session(
    conversation: ConversationData,
    assignments_by_agent_id: dict[str, int],
    messages: list[AgentLabMessage] | None = None,
    *,
    messages_before_seq: int | None = None,
    available_agent_ids: set[str],
) -> AgentLabSession:
    payload = agent_lab_sessions.agent_lab_payload(conversation)
    stored_candidates = agent_lab_sessions.stored_candidates(conversation, payload=payload)
    candidates = [
        AgentLabSessionCandidate(
            **candidate.model_dump(),
            tool_count=assignments_by_agent_id.get(candidate.agent_id, 0),
            is_available=candidate.agent_id in available_agent_ids,
        )
        for candidate in stored_candidates
    ]
    result = AgentLabSession(
        id=conversation.id,
        title=conversation.title or _DEFAULT_AGENT_LAB_TITLE,
        created_at=_iso(conversation.created_at),
        updated_at=_iso(conversation.updated_at),
        candidates=candidates,
        read_only=any(candidate.agent_id not in available_agent_ids for candidate in stored_candidates),
        tool_behavior=stored_tool_behavior(payload),
        source_conversation_id=payload.get("source_conversation_id"),
        source_seed=(
            AgentLabSeedAudit.model_validate(payload["source_seed"])
            if isinstance(payload.get("source_seed"), dict)
            else None
        ),
        evaluation_source=payload.get("evaluation_source"),
        evaluation_runs=[],
        execution_issues=payload.get("source_execution_issues", []),
        messages=messages or [],
        messages_has_more=messages_before_seq is not None,
        messages_before_seq=messages_before_seq,
        auto=agent_lab_auto_state(conversation),
    )
    if result.evaluation_source is not None and not result.evaluation_source.baseline_configuration_verified:
        result.execution_issues.insert(
            0,
            "The original run has no saved agent configuration. "
            "New comparisons check for changes from this Lab session; "
            "they cannot verify the original agent configuration.",
        )
    return result


async def require_agent_lab_session(
    session_id: str,
    user_id: str,
    *,
    access_level: ConversationGrantAccessLevel = "viewer",
) -> ConversationData:
    await require_conversation_access(session_id, user_id, required_access_level=access_level)
    conversation = await ConversationService.get_conversation(session_id)
    if conversation is None:
        raise ApiError(404, ErrorCode.AGENT_LAB_SESSION_NOT_FOUND, f"Agent Lab session '{session_id}' not found")
    if not is_agent_lab_session_conversation(conversation):
        raise ApiError(
            404, ErrorCode.AGENT_LAB_SESSION_NOT_FOUND, f"Conversation '{session_id}' is not an Agent Lab session"
        )
    return conversation


async def _session_messages(
    session_id: str,
    candidates: list[AgentLabExperimentCandidate],
    *,
    before_seq: int | None = None,
) -> tuple[list[AgentLabMessage], int | None]:
    parts = await ConversationService.get_conversation_parts(
        session_id,
        part_type="system_event",
        limit=AGENT_LAB_SESSION_MESSAGE_PART_LIMIT + 1,
        max_seq=None if before_seq is None else before_seq - 1,
        newest_first=True,
        extra_metadata_contains={agent_lab_sessions.AGENT_LAB_EVENT_KEY: agent_lab_sessions.AGENT_LAB_MESSAGE_EVENT},
    )
    visible_parts = list(reversed(parts[:AGENT_LAB_SESSION_MESSAGE_PART_LIMIT]))
    has_more = len(parts) > AGENT_LAB_SESSION_MESSAGE_PART_LIMIT
    conversation_id_by_candidate_id = {candidate.id: candidate.conversation_id for candidate in candidates}
    stored_messages = [(part, agent_lab_sessions.stored_message_responses(part)) for part in visible_parts]

    message_ids_by_conversation: dict[str, list[str]] = {}
    for _, responses in stored_messages:
        for response in responses:
            conversation_id = conversation_id_by_candidate_id.get(response.candidate_id)
            if conversation_id is None:
                raise ApiError(
                    409,
                    ErrorCode.AGENT_LAB_CANDIDATE_REFERENCE_INVALID,
                    f"Agent Lab message references unknown candidate '{response.candidate_id}' "
                    f"in experiment '{session_id}'",
                )
            if response.observed:
                continue
            message_ids_by_conversation.setdefault(conversation_id, []).append(response.message_id)
    unique_message_ids_by_conversation = {
        conversation_id: tuple(dict.fromkeys(message_ids))
        for conversation_id, message_ids in message_ids_by_conversation.items()
    }
    runs_by_response_message_id = await get_agent_lab_run_states(unique_message_ids_by_conversation)
    prompt_uses = await get_system_prompt_uses(
        list(conversation_id_by_candidate_id.values()),
        message_ids=[response.message_id for _, responses in stored_messages for response in responses],
    )
    agent_ids_by_candidate_id = {candidate.id: candidate.agent_id for candidate in candidates}

    messages: list[AgentLabMessage] = []
    for part, stored_responses in stored_messages:
        metadata = part.extra_metadata
        responses = []
        has_observed_response = any(response.observed for response in stored_responses)
        for response in stored_responses:
            conversation_id = conversation_id_by_candidate_id[response.candidate_id]
            run = runs_by_response_message_id.get((conversation_id, response.message_id))
            responses.append(
                AgentLabMessageResponse(
                    **response.model_dump(),
                    system_prompt_provenance=[
                        use
                        for use in prompt_uses.get(conversation_id, [])
                        if use.message_id == response.message_id
                        and use.agent_id == agent_ids_by_candidate_id[response.candidate_id]
                    ],
                    status=(
                        "completed"
                        if response.observed
                        else run.status
                        if run is not None
                        else "idle"
                        if has_observed_response
                        else "dispatch_pending"
                    ),
                    error_info=run.error_info if run is not None else None,
                )
            )
        messages.append(
            AgentLabMessage(
                id=str(metadata.get("message_id") or part.id),
                request_id=(
                    metadata["submission"].get("request_id") if isinstance(metadata.get("submission"), dict) else None
                ),
                prompt=part.content or "",
                created_at=_iso(part.started_at or part.completed_at),
                responses=responses,
                attachments=metadata.get("attachments", []),
                tool_behavior=stored_tool_behavior(metadata),
            )
        )
    return messages, visible_parts[0].seq if has_more else None


async def _create_agent_lab_candidate_conversation(
    *,
    user_id: str,
    title: str,
    experiment_id: str,
    candidate: AgentLabCandidate,
    session: DbSession,
) -> tuple[AgentLabCandidate, ConversationData]:
    candidate_conversation = await ConversationService.create_conversation(
        session=session,
        owner_user_id=user_id,
        title=f"{title} - {candidate.display_name}",
        agent_id=candidate.agent_id,
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        origin_id=f"{_CANDIDATE_ORIGIN_ID_PREFIX}:{uuid.uuid4().hex}",
        metadata={
            AGENT_LAB_METADATA_KEY: {
                AGENT_LAB_EXPERIMENT_ID_KEY: experiment_id,
                AGENT_LAB_CANDIDATE_ID_KEY: candidate.id,
            }
        },
    )
    return candidate, candidate_conversation


async def _create_seeded_agent_lab_message(
    *,
    session_id: str,
    candidates: list[AgentLabExperimentCandidate],
    seed: AgentLabSeed,
    session: DbSession | None = None,
    tool_behavior: ToolBehavior | None = None,
) -> AgentLabMessage:
    message_id = f"labmsg_{uuid.uuid4().hex}"
    source_candidate = next((candidate for candidate in candidates if candidate.agent_id == seed.source_agent_id), None)
    if source_candidate is None:
        raise ValueError(f"Seed source agent '{seed.source_agent_id}' is not selected")
    source_candidate_id = source_candidate.id
    stored_responses = [
        AgentLabStoredMessageResponse(
            candidate_id=candidate.id,
            message_id=f"{message_id}_{index}",
            content=seed.response if candidate.id == source_candidate_id else "",
            observed=candidate.id == source_candidate_id,
            runtime_overrides=(
                (candidate.runtime_overrides if candidate.runtime_overrides is not None else AgentRuntimeOverrides())
                if candidate.id == source_candidate_id
                else None
            ),
        )
        for index, candidate in enumerate(candidates)
    ]
    return await _persist_agent_lab_message(
        session_id=session_id,
        message_id=message_id,
        session=session,
        prompt=seed.prompt,
        stored_responses=stored_responses,
        attachments=seed.attachments,
        tool_behavior=tool_behavior,
    )


async def _require_configurable_agent_lab_session(
    session_id: str,
    user_id: str,
) -> tuple[ConversationData, dict[str, Any], list[Any], set[str]]:
    """Return the session, its payload, its pre-comparison prompt parts and the available candidate agent ids."""
    conversation = await require_agent_lab_session(session_id, user_id, access_level="editor")
    available_agent_ids = await agent_lab_sessions.require_writable_agent_lab_session(conversation)
    payload = agent_lab_sessions.agent_lab_payload(conversation)
    message_parts = await _session_message_parts_for_mutation(session_id)
    allowed_message_count = 1 if isinstance(payload.get("source_seed"), dict) else 0
    if len(message_parts) > allowed_message_count:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_CANDIDATES_LOCKED,
            "Agent Lab candidates can only be changed before comparison prompts are sent",
        )
    return conversation, payload, message_parts, available_agent_ids


async def _session_message_parts_for_mutation(session_id: str) -> list[Any]:
    """The oldest two prompt parts: enough to read the seed and to tell whether comparisons followed it."""
    return await ConversationService.get_conversation_parts(
        session_id,
        part_type="system_event",
        limit=2,
        extra_metadata_contains={agent_lab_sessions.AGENT_LAB_EVENT_KEY: agent_lab_sessions.AGENT_LAB_MESSAGE_EVENT},
    )


async def _commit_agent_lab_candidate_change(conversation: ConversationData, **changes: Any) -> ConversationData:
    try:
        return await commit_candidate_change(conversation, **changes)
    except AgentLabCandidateLocked as exc:
        raise ApiError(409, ErrorCode.AGENT_LAB_CANDIDATES_LOCKED, str(exc)) from exc
    except AgentLabCandidateConflict as exc:
        raise ApiError(409, ErrorCode.AGENT_LAB_CANDIDATE_CONFLICT, str(exc)) from exc


def _stored_message_id(part: Any) -> str:
    metadata = part.extra_metadata if isinstance(part.extra_metadata, dict) else {}
    message_id = metadata.get("message_id")
    return str(message_id or part.id)


def _candidate_with_next_slot_id(
    candidate: AgentLabCandidate,
    existing_candidates: Sequence[AgentLabStoredCandidate],
) -> AgentLabCandidate:
    occurrence = sum(item.agent_id == candidate.agent_id for item in existing_candidates) + 1
    if occurrence == 1:
        return candidate
    return candidate.model_copy(update={"id": f"{candidate.id}__agent_lab_slot_{occurrence}"})


def _seed_candidate_id(payload: dict[str, Any], candidates: Sequence[AgentLabStoredCandidate]) -> str | None:
    source_seed = payload.get("source_seed")
    if not isinstance(source_seed, dict):
        return None
    source_agent_id = source_seed.get("source_agent_id")
    if not isinstance(source_agent_id, str):
        return None
    return next((candidate.id for candidate in candidates if candidate.agent_id == source_agent_id), None)


def _candidate_change_metadata(
    conversation: ConversationData,
    candidates: Sequence[AgentLabExperimentCandidate],
) -> dict[str, Any]:
    payload = agent_lab_sessions.agent_lab_payload(conversation)
    return {
        AGENT_LAB_METADATA_KEY: {
            **payload,
            AGENT_LAB_CANDIDATES_KEY: [_stored_candidate_payload(candidate) for candidate in candidates],
        }
    }


def _proposal_with_effective_config(
    proposal: AgentLabProposal,
    effective_config: CandidateConfigOverrides,
) -> AgentLabProposal:
    """Keep stored change values equal to the validated runtime config."""
    effective_values = effective_config.change_values()
    missing_paths = [change.path.value for change in proposal.changes if change.path.value not in effective_values]
    if missing_paths:
        raise ValueError(f"Effective Agent Lab configuration is missing changed paths: {missing_paths}")
    changes = [change.model_copy(update={"value": effective_values[change.path.value]}) for change in proposal.changes]
    return proposal.model_copy(update={"changes": changes, "effective_config": effective_config})


async def _created_agents_for_session(session_id: str) -> list[AgentLabCreatedAgent]:
    async with tenant_session_scope(None) as session:
        agents = await list_lab_created_agents(session, session_id)
    return [
        AgentLabCreatedAgent(
            agent_id=agent.id,
            name=agent.name,
            description=agent.description or "",
            candidate_id=cast(dict[str, Any], agent.extra_metadata)["agent_lab_origin"]["candidate_id"],
            **promotion_receipt_fields(cast(dict[str, Any], agent.extra_metadata)),
        )
        for agent in agents
    ]


async def _persist_agent_lab_message(
    *,
    session_id: str,
    message_id: str,
    prompt: str,
    stored_responses: list[AgentLabStoredMessageResponse],
    attachments: list[AttachmentFileMetadataResponse] | None = None,
    session: DbSession | None = None,
    submission: dict[str, str] | None = None,
    tool_behavior: ToolBehavior | None = None,
) -> AgentLabMessage:
    session_kwargs: dict[str, Any] = {"session": session} if session is not None else {}
    has_observed_response = any(response.observed for response in stored_responses)
    part = await SystemEventStore.add_system_event_part(
        conversation_id=session_id,
        content=prompt,
        part_id=message_id,
        **session_kwargs,
        extra_metadata={
            agent_lab_sessions.AGENT_LAB_EVENT_KEY: agent_lab_sessions.AGENT_LAB_MESSAGE_EVENT,
            "message_id": message_id,
            **({"submission": submission} if submission is not None else {}),
            "responses": [_stored_message_response_payload(response) for response in stored_responses],
            **({"tool_behavior": tool_behavior.model_dump(mode="json")} if tool_behavior is not None else {}),
            **({"attachments": [item.model_dump() for item in attachments]} if attachments else {}),
        },
    )
    return AgentLabMessage(
        id=message_id,
        tool_behavior=tool_behavior,
        request_id=submission.get("request_id") if submission is not None else None,
        prompt=prompt,
        attachments=attachments or [],
        created_at=_iso(part.started_at),
        responses=[
            AgentLabMessageResponse(
                **response.model_dump(),
                status=("completed" if response.observed else "idle" if has_observed_response else "dispatch_pending"),
            )
            for response in stored_responses
        ],
    )
