"""Agent Lab endpoints.

Agent Lab is a lightweight comparison surface over existing AgentFlow conversations:
one parent experiment conversation stores the selected candidates and one candidate
conversation per candidate stores that candidate's normal persisted response history.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from typing import Any, Literal
import uuid

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.api_errors import ApiError, api_error_responses
from app.endpoints.attachment_access import gather_authorized_attachment_metadata_by_file_id
from app.endpoints.attachments import AttachmentFileMetadataResponse, _attachment_file_metadata_response
from app.endpoints.conversation_title_generation import (
    generate_title_background,
    log_title_generation_error,
)
from app.endpoints.execution_principal import get_execution_principal
from app.endpoints.knowledge_base_scope import bind_knowledge_base_scope_authority
from app.endpoints.meta import tenant_model_payloads
from app.endpoints.principal_guards import is_tenant_admin_principal, require_tenant_admin_principal
from app.endpoints.shared import (
    AgentRuntimeOverrides,
    InlinePromptBlock,
    RecordedAgentRuntimeOverrides,
    _validate_attachment_id_list,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from framework.agents.agent_factory import AgentFactory
from framework.agents.display_name import resolve_agent_display_name
from framework.agents.sub_agent import SubAgent as SubAgentBase
from framework.budget.context import BudgetContext
from framework.citations.egress import expand_visible_citation_parts
from framework.database.base import (
    AGENT_LAB_ORIGIN_TYPE,
    AGENT_TEXT_PART_TYPE,
    ConversationData,
    ConversationGrantAccessLevel,
    ConversationRunStatus,
)
from framework.database.connection import get_database
from framework.execution.scoped_runtime import capture_runtime_model_policy_overlay
from framework.llm.llm_config import (
    LLM_CONFIG_KEYS,
    LLMGenerationConfig,
    build_llm_config,
    merge_inherited_llm_config,
)
from framework.llm.model_registry import get_model_spec
from framework.llm.reasoning import (
    ReasoningNotSupportedError,
    reasoning_effort_as_reasoning,
    supported_reasoning_efforts_payload,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_lab_recommendations import (
    AgentLabAutoState,
    AgentLabChangePath,
    AgentLabEffectiveConfig,
    AgentLabEvidenceSnapshot,
    AgentLabFeedback,
    AgentLabProposal,
    AgentLabRecommendationAttempt,
    AgentLabStoredProposal,
)
from framework.models.agent_models import AGENT_TOOL_COUNT_DESCRIPTION, AgentConfig
from framework.models.enums import ExecutionType
from framework.models.evaluation_lab import EvaluationLabRunReference, EvaluationLabSource
from framework.prompts.catalog import build_prompt_block_catalog
from framework.prompts.catalog_projection import load_agent_prompt_block_catalog
from framework.registry import tool_registry
from framework.security.redaction import redact_text
from framework.services import conversation_title_store
from framework.services.access_control_service import require_conversation_access
from framework.services.agent_lab_conversations import (
    AGENT_LAB_CANDIDATE_ID_KEY,
    AGENT_LAB_CANDIDATES_KEY,
    AGENT_LAB_EXPERIMENT_ID_KEY,
    AGENT_LAB_METADATA_KEY,
    is_agent_lab_candidate_conversation,
    is_agent_lab_session_conversation,
)
from framework.services.agent_lab_reads import (
    get_agent_lab_run_states,
    list_available_agent_lab_agent_ids,
    load_agent_lab_candidate_data,
)
from framework.services.agent_lab_recommendation_jobs import (
    enqueue_agent_lab_recommendation,
    expire_agent_lab_recommendation_if_stale,
    recommendation_job_id,
    remove_agent_lab_recommendation_evidence,
)
from framework.services.agent_lab_recommendations import (
    AgentLabEvidenceTooLarge,
    agent_lab_auto_state,
    build_evidence_snapshot,
    update_agent_lab_auto_state,
)
from framework.services.agent_lab_resource_reads import (
    get_agent_lab_available_resource_ids,
    get_agent_lab_resource_options,
)
from framework.services.agent_tool_assignment_service import (
    get_active_agent_tool_assignments,
    get_active_agent_tool_counts,
)
from framework.services.conversation_service import ConversationService
from framework.services.conversation_trace_service import get_conversation_trace
from framework.services.execution_service import ExecutionService
from framework.services.knowledge_base_scope_service import runtime_knowledge_base_assignment_authorizer
from framework.services.prompt_config_service import get_prompt_config_service
from framework.services.subagent_service import SubAgentService
from framework.services.tenant_llm_service import (
    TenantModelPolicyError,
    resolve_tenant_model,
)
from framework.services.tool_service import ToolData, ToolService, tool_runtime_from_data
from framework.tools.argument_locks import configured_locked_arguments
from framework.tools.catalog import SYSTEM_TOOL_SOURCE
from framework.utils.async_tasks import fire_and_forget
from framework.utils.icon_resolver import get_icon_metadata

router = APIRouter(prefix="/agent-lab", tags=["Agent Lab"])
logger = get_logger()

_AGENT_LAB_EVENT_KEY = "agent_lab_event"
_AGENT_LAB_MESSAGE_EVENT = "message"
_MIN_CANDIDATES = 1
_MAX_CANDIDATES = 6
_TITLE_MAX_CHARS = 120
_PROMPT_MAX_CHARS = 20000
_SESSION_MESSAGE_PART_LIMIT = 100
_CANDIDATE_ORIGIN_ID_PREFIX = AGENT_LAB_METADATA_KEY
_DEFAULT_AGENT_LAB_TITLE = "Agent Lab"
_DEFAULT_CONVERSATION_TITLE = "New Conversation"
_TITLE_MODE_AUTO = "auto"
_TITLE_MODE_MANUAL = "manual"
_OBSERVED_RESPONSE_MAX_CHARS = 100_000


def _runtime_defaults_from_agent_config(agent: AgentConfig) -> AgentRuntimeOverrides | None:
    """Snapshot the runtime settings that Agent Lab can vary per candidate."""
    values = {
        field_name: agent.llm_config[field_name]
        for field_name in AgentRuntimeOverrides.model_fields
        if field_name in agent.llm_config
    }
    values["enable_reflection"] = agent.enable_reflection
    values["memory_policy"] = agent.memory_policy
    values["retrieval_mode"] = agent.retrieval_mode
    try:
        return AgentRuntimeOverrides.model_validate(values)
    except Exception as exc:  # noqa: BLE001 - catalog data must not break candidate discovery.
        logger.warning(
            f"Could not snapshot runtime defaults for Agent Lab agent '{agent.id or agent.name}': {exc}",
            event="agent_lab_runtime_defaults_snapshot_failed",
            data={"agent_id": agent.id, "agent_name": agent.name},
        )
        return None


class AgentLabStoredCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    kind: Literal["agent", "sub_agent"]
    agent_id: str
    parent_agent_id: str | None = None
    name: str
    display_name: str
    description: str = ""
    icon: str | None = None
    icon_display: str | None = None
    icon_color: str | None = None
    runtime_defaults: AgentRuntimeOverrides | None = None
    runtime_overrides: AgentRuntimeOverrides | None = None


class AgentLabCandidate(AgentLabStoredCandidate):
    tool_count: int = Field(description=AGENT_TOOL_COUNT_DESCRIPTION)
    is_available: bool = True


class AgentLabExperimentCandidate(AgentLabStoredCandidate):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str

    @model_validator(mode="before")
    @classmethod
    def _discard_stored_icon_type(cls, data: Any) -> Any:
        # Stored candidates may carry `icon_type`; it is discarded.
        if isinstance(data, dict) and "icon_type" in data:
            return {key: value for key, value in data.items() if key != "icon_type"}
        return data


class AgentLabSessionCandidate(AgentLabCandidate):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str


class AgentLabStoredMessageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_id: str
    message_id: str
    content: str = ""
    observed: bool = False
    runtime_overrides: RecordedAgentRuntimeOverrides | None = None
    effective_config: AgentLabEffectiveConfig | None = None
    recommended: bool = False
    recommended_reason: str | None = Field(default=None, max_length=2000)


class AgentLabMessageResponse(AgentLabStoredMessageResponse):
    status: ConversationRunStatus | Literal["idle", "dispatch_pending"] | None = None
    error_info: dict[str, Any] | None = None


class AgentLabMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    prompt: str
    created_at: str
    responses: list[AgentLabMessageResponse]
    attachments: list[AttachmentFileMetadataResponse] = Field(default_factory=list)


class AgentLabSession(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    title: str
    created_at: str
    updated_at: str
    candidates: list[AgentLabSessionCandidate]
    read_only: bool = False
    source_conversation_id: str | None = None
    source_seed: AgentLabSeedAudit | None = None
    evaluation_source: EvaluationLabSource | None = None
    evaluation_runs: list[EvaluationLabRunReference] = Field(default_factory=list)
    created_agents: list[AgentLabCreatedAgent] = Field(default_factory=list)
    execution_issues: list[str] = Field(default_factory=list)
    messages: list[AgentLabMessage] = Field(default_factory=list)
    messages_has_more: bool = False
    auto: AgentLabAutoState = Field(default_factory=AgentLabAutoState)


class AgentLabCandidateListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidates: list[AgentLabCandidate]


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
    attachments: list[AttachmentFileMetadataResponse] = Field(default_factory=list)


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
    candidate_ids: list[str]
    seed: AgentLabSeedRequest | None = None

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_exact_string(value, "title", max_chars=_TITLE_MAX_CHARS)

    @field_validator("candidate_ids")
    @classmethod
    def validate_candidate_ids(cls, value: list[str]) -> list[str]:
        if not isinstance(value, list):
            raise ValueError("candidate_ids must be a list")
        return [_validate_exact_string(item, "candidate_ids item") for item in value]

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
        return _validate_exact_string(value, "candidate_id")


class AgentLabCreateMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(default="", max_length=_PROMPT_MAX_CHARS)
    attachment_ids: list[str] | None = None

    @field_validator("attachment_ids")
    @classmethod
    def validate_attachment_ids(cls, value: list[str] | None) -> list[str] | None:
        return _validate_attachment_id_list(value)

    @field_validator("message")
    @classmethod
    def validate_message(cls, value: str) -> str:
        return _validate_exact_string(value, "message", max_chars=_PROMPT_MAX_CHARS) if value else value

    @model_validator(mode="after")
    def require_content(self) -> AgentLabCreateMessageRequest:
        if not self.message and not self.attachment_ids:
            raise ValueError("A message or attachments are required")
        return self


class AgentLabCreateMessageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: AgentLabMessage


class AgentLabRecommendationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    feedback: AgentLabFeedback = Field(default_factory=AgentLabFeedback)


class AgentLabProposalUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposal: AgentLabProposal
    revision: int = Field(ge=0)


class AgentLabPromotionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=255)
    description: str = Field(default="", max_length=2000)
    evaluation_run_id: str | None = Field(default=None, min_length=1, max_length=255)
    candidate_position: int | None = Field(default=None, strict=True, ge=0)

    @model_validator(mode="after")
    def evaluated_selection(self) -> AgentLabPromotionRequest:
        if (self.evaluation_run_id is None) != (self.candidate_position is None):
            raise ValueError("Select both the evaluation run and configuration position")
        return self

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _validate_exact_string(value, "name", max_chars=255)


class AgentLabPromotedAgent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str
    name: str
    description: str


class AgentLabCreatedAgent(AgentLabPromotedAgent):
    candidate_id: str


class AgentLabUpdateCandidateOverridesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runtime_overrides: AgentRuntimeOverrides | None

    @model_validator(mode="after")
    def validate_runtime_overrides(self) -> AgentLabUpdateCandidateOverridesRequest:
        if self.runtime_overrides is not None and not self.runtime_overrides.model_dump(exclude_none=True):
            raise ValueError("runtime_overrides must be null or include at least one override")
        return self


class AgentLabUpdateMessageResponseRequest(BaseModel):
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


class AgentLabUpdateMessageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    response: AgentLabStoredMessageResponse


def _stored_message_response_payload(response: AgentLabStoredMessageResponse) -> dict[str, Any]:
    payload = response.model_dump()
    if not response.content:
        payload.pop("content", None)
    if not response.observed:
        payload.pop("observed", None)
    if response.runtime_overrides is None:
        payload.pop("runtime_overrides", None)
    else:
        payload["runtime_overrides"] = response.runtime_overrides.model_dump(exclude_none=True)
    if response.effective_config is None:
        payload.pop("effective_config", None)
    else:
        payload["effective_config"] = response.effective_config.model_dump(exclude_none=True)
    return payload


def _agent_lab_tool_definition(tool: ToolData) -> dict[str, Any]:
    """An assigned tool's schema as the agent receives it: without its fixed and system-value arguments."""
    try:
        runtime_tool = (
            tool_registry.get_tool(tool.name) if tool.source == SYSTEM_TOOL_SOURCE else tool_runtime_from_data(tool)
        )
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Assigned tool '{tool.name}' cannot be loaded: {redact_text(str(exc), max_chars=500)}",
        ) from exc
    if runtime_tool is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"The definition for assigned tool '{tool.name}' is unavailable",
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
    if not isinstance(payload.get(AGENT_LAB_CANDIDATES_KEY), list):
        return {}
    return payload


def _agent_lab_metadata(
    *,
    candidates: Sequence[AgentLabStoredCandidate],
    title_mode: str,
    source_conversation_id: str | None = None,
    source_seed: AgentLabSeedAudit | None = None,
    auto: AgentLabAutoState | None = None,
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
    return payload


def _stored_candidate_payload(
    candidate: AgentLabStoredCandidate,
) -> dict[str, Any]:
    return candidate.model_dump(exclude={"tool_count", "is_available"}, exclude_none=True)


def _conversation_title(conversation: ConversationData) -> str:
    return conversation.title if isinstance(conversation.title, str) else ""


def _agent_lab_should_auto_title(conversation: ConversationData) -> bool:
    payload = _agent_lab_payload(conversation)
    title_mode = payload.get("title_mode")
    if title_mode == _TITLE_MODE_MANUAL:
        return False

    return _conversation_title(conversation).strip() in {_DEFAULT_CONVERSATION_TITLE, _DEFAULT_AGENT_LAB_TITLE}


def _agent_lab_list_title(conversation: ConversationData, first_prompt: str | None) -> str:
    """Use a persisted first prompt to identify an auto-titled lab in lists."""
    title = _conversation_title(conversation).strip()
    payload = _agent_lab_payload(conversation)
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
        except Exception as exc:  # noqa: BLE001 - title setup must not fail the persisted chat turn.
            on_error(exc)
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
        if is_sub_agent and not implementation._sub_agent_definition.parents:
            internal_names.add(agent_name)
    return internal_names


def _is_hidden_unparented_agent(agent: AgentConfig, internal_system_sub_agent_names: set[str]) -> bool:
    if agent.is_system_agent and agent.name in internal_system_sub_agent_names:
        return True
    metadata = agent.metadata or {}
    if isinstance(metadata, dict) and metadata.get("ui_created") is True:
        # Adopted agents are intentional independent roots, not orphaned sub-agents.
        return not any(
            isinstance(origin := metadata.get(key), dict)
            and isinstance(origin.get(identifier), str)
            and bool(origin[identifier])
            for key, identifier in (("agent_lab_origin", "session_id"), ("evaluation_origin", "run_id"))
        )
    return False


async def _agent_lab_candidates() -> list[AgentLabCandidate]:
    data = await load_agent_lab_candidate_data()
    agents = data.agents
    overrides = data.display_names
    parent_ids_by_child = data.parent_ids
    internal_system_sub_agent_names = _internal_system_sub_agent_names()
    assignments_by_agent_id = data.tool_counts

    candidates: list[AgentLabCandidate] = []
    seen_agent_ids: set[str] = set()
    for agent in agents:
        if not agent.id or agent.id in seen_agent_ids:
            continue
        parent_agent_id = parent_ids_by_child.get(agent.id)
        if parent_agent_id is None and _is_hidden_unparented_agent(agent, internal_system_sub_agent_names):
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


async def _resolve_candidates(candidate_ids: list[str]) -> list[AgentLabCandidate]:
    candidates_by_id = {candidate.id: candidate for candidate in await _agent_lab_candidates()}
    missing = [candidate_id for candidate_id in candidate_ids if candidate_id not in candidates_by_id]
    if missing:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Unknown Agent Lab candidates: {missing}")
    resolved: list[AgentLabCandidate] = []
    for candidate_id in candidate_ids:
        candidate = _candidate_with_next_slot_id(candidates_by_id[candidate_id], resolved)
        resolved.append(candidate)
    return resolved


def _stored_candidates(
    conversation: ConversationData,
    *,
    payload: dict[str, Any] | None = None,
) -> list[AgentLabExperimentCandidate]:
    session_payload = payload if payload is not None else _agent_lab_payload(conversation)
    raw_candidates = session_payload.get(AGENT_LAB_CANDIDATES_KEY)
    if not isinstance(raw_candidates, list):
        return []
    return [AgentLabExperimentCandidate.model_validate(item) for item in raw_candidates]


def _conversation_to_session(
    conversation: ConversationData,
    assignments_by_agent_id: dict[str, int],
    messages: list[AgentLabMessage] | None = None,
    *,
    messages_has_more: bool = False,
    available_agent_ids: set[str],
) -> AgentLabSession:
    payload = _agent_lab_payload(conversation)
    stored_candidates = _stored_candidates(conversation, payload=payload)
    visible_stored_candidates = stored_candidates[:_MAX_CANDIDATES]
    visible_candidate_ids = {candidate.id for candidate in visible_stored_candidates}
    candidates = [
        AgentLabSessionCandidate(
            **candidate.model_dump(),
            tool_count=assignments_by_agent_id.get(candidate.agent_id, 0),
            is_available=candidate.agent_id in available_agent_ids,
        )
        for candidate in visible_stored_candidates
    ]
    should_filter_excess_candidates = len(stored_candidates) > _MAX_CANDIDATES
    visible_messages = [
        message.model_copy(
            update={
                "responses": (
                    [response for response in message.responses if response.candidate_id in visible_candidate_ids]
                    if should_filter_excess_candidates
                    else message.responses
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
        candidates=candidates,
        read_only=any(candidate.agent_id not in available_agent_ids for candidate in stored_candidates),
        source_conversation_id=payload.get("source_conversation_id"),
        source_seed=(
            AgentLabSeedAudit.model_validate(payload["source_seed"])
            if isinstance(payload.get("source_seed"), dict)
            else None
        ),
        evaluation_source=payload.get("evaluation_source"),
        evaluation_runs=[],
        messages=visible_messages,
        messages_has_more=messages_has_more,
        auto=agent_lab_auto_state(conversation),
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


async def _session_messages(
    session_id: str,
    candidates: list[AgentLabExperimentCandidate],
) -> tuple[list[AgentLabMessage], bool]:
    parts = await ConversationService.get_conversation_parts(
        session_id,
        part_type="system_event",
        limit=_SESSION_MESSAGE_PART_LIMIT + 1,
        extra_metadata_contains={_AGENT_LAB_EVENT_KEY: _AGENT_LAB_MESSAGE_EVENT},
    )
    visible_parts = parts[:_SESSION_MESSAGE_PART_LIMIT]
    has_more = len(parts) > _SESSION_MESSAGE_PART_LIMIT
    conversation_id_by_candidate_id = {candidate.id: candidate.conversation_id for candidate in candidates}
    stored_messages: list[tuple[Any, list[AgentLabStoredMessageResponse]]] = []
    for part in visible_parts:
        metadata = part.extra_metadata or {}
        if not isinstance(metadata, dict):
            continue
        raw_responses = metadata.get("responses")
        responses = (
            [AgentLabStoredMessageResponse.model_validate(item) for item in raw_responses]
            if isinstance(raw_responses, list)
            else []
        )
        stored_messages.append((part, responses))

    message_ids_by_conversation: dict[str, list[str]] = {}
    for _, responses in stored_messages:
        for response in responses:
            conversation_id = conversation_id_by_candidate_id.get(response.candidate_id)
            if conversation_id is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Agent Lab message references unknown candidate '{response.candidate_id}' "
                        f"in experiment '{session_id}'"
                    ),
                )
            if response.observed:
                continue
            message_ids_by_conversation.setdefault(conversation_id, []).append(response.message_id)
    unique_message_ids_by_conversation = {
        conversation_id: tuple(dict.fromkeys(message_ids))
        for conversation_id, message_ids in message_ids_by_conversation.items()
    }
    runs_by_response_message_id = await get_agent_lab_run_states(unique_message_ids_by_conversation)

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
                prompt=part.content or "",
                created_at=_iso(part.started_at or part.completed_at),
                responses=responses,
                attachments=metadata.get("attachments", []),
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
        or (
            not user_part.content.strip()
            and not (user_part.enrichment_data is not None and user_part.enrichment_data.get("attachments"))
        )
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

    source_attachment_ids = (
        [item["file_id"] for item in user_part.enrichment_data.get("attachments", [])]
        if user_part.enrichment_data is not None
        else []
    )
    source_attachments = await gather_authorized_attachment_metadata_by_file_id(source_attachment_ids, current_user)
    return AgentLabSeed(
        source_conversation_id=source_conversation.id,
        source_assistant_part_id=assistant_part.id,
        source_user_part_id=user_part.id,
        source_agent_id=request.source_agent_id,
        prompt=user_part.content,
        response=assistant_part.content,
        source_runtime_defaults=source_runtime_defaults,
        attachments=[_attachment_file_metadata_response(item) for item in source_attachments.values()],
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


async def _create_agent_lab_candidate_conversation(
    *,
    user_id: str,
    title: str,
    experiment_id: str,
    candidate: AgentLabCandidate,
) -> tuple[AgentLabCandidate, ConversationData]:
    candidate_conversation = await ConversationService.create_conversation(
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
) -> AgentLabMessage:
    message_id = f"labmsg_{uuid.uuid4().hex}"
    source_candidate = next((candidate for candidate in candidates if candidate.agent_id == seed.source_agent_id), None)
    if source_candidate is None:
        raise ValueError(f"Seed source agent '{seed.source_agent_id}' is not selected")
    source_candidate_id = source_candidate.id
    runtime_overrides_by_candidate_id = {candidate.id: candidate.runtime_overrides for candidate in candidates}
    stored_responses = [
        AgentLabStoredMessageResponse(
            candidate_id=candidate.id,
            message_id=f"{message_id}_{index}",
            content=seed.response if candidate.id == source_candidate_id else "",
            observed=candidate.id == source_candidate_id,
            runtime_overrides=runtime_overrides_by_candidate_id.get(candidate.id),
        )
        for index, candidate in enumerate(candidates)
    ]
    return await _persist_agent_lab_message(
        session_id=session_id,
        message_id=message_id,
        prompt=seed.prompt,
        stored_responses=stored_responses,
        attachments=seed.attachments,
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
        extra_metadata_contains={_AGENT_LAB_EVENT_KEY: _AGENT_LAB_MESSAGE_EVENT},
    )
    allowed_message_count = 1 if isinstance(payload.get("source_seed"), dict) else 0
    if len(message_parts) > allowed_message_count:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Agent Lab candidates can only be changed before comparison prompts are sent",
        )
    return conversation, payload, message_parts


async def _available_agent_lab_agent_ids() -> set[str]:
    return await list_available_agent_lab_agent_ids(_internal_system_sub_agent_names())


async def _require_writable_agent_lab_session(conversation: ConversationData) -> None:
    source = _agent_lab_payload(conversation).get("evaluation_source")
    if source is not None:
        from app.endpoints.agent_lab_evaluations import _require_source_unchanged

        payload = _agent_lab_payload(conversation)
        await _require_source_unchanged(
            EvaluationLabSource.model_validate(source),
            payload["source_seed"]["source_agent_id"],
            conversation.owner_user_id,
        )
    available_agent_ids = await _available_agent_lab_agent_ids()
    unavailable_candidates = [
        candidate.display_name
        for candidate in _stored_candidates(conversation)
        if candidate.agent_id not in available_agent_ids
    ]
    if unavailable_candidates:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Agent Lab session is read-only because these candidates are no longer available: "
                f"{', '.join(unavailable_candidates)}"
            ),
        )


async def _require_writable_agent_lab_conversation(
    conversation: ConversationData,
    *,
    parent_conversation: ConversationData | None = None,
) -> None:
    """Apply the Agent Lab write policy to an experiment or candidate conversation."""
    if is_agent_lab_session_conversation(conversation):
        await _require_writable_agent_lab_session(conversation)
        return
    if not is_agent_lab_candidate_conversation(conversation):
        if getattr(conversation, "origin_type", None) == AGENT_LAB_ORIGIN_TYPE:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Conversation '{getattr(conversation, 'id', 'unknown')}' is not a valid Agent Lab record",
            )
        return
    metadata = conversation.metadata.get(AGENT_LAB_METADATA_KEY, {})
    experiment_id = metadata.get(AGENT_LAB_EXPERIMENT_ID_KEY) if isinstance(metadata, dict) else None
    parent = parent_conversation or await ConversationService.get_conversation(experiment_id)
    if parent is None or not is_agent_lab_session_conversation(parent):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Agent Lab experiment '{experiment_id}' is no longer available",
        )
    await _require_writable_agent_lab_session(parent)


async def _session_message_parts_for_mutation(session_id: str) -> list[Any]:
    parts = await ConversationService.get_conversation_parts(
        session_id,
        part_type="system_event",
        limit=_SESSION_MESSAGE_PART_LIMIT + 1,
        extra_metadata_contains={_AGENT_LAB_EVENT_KEY: _AGENT_LAB_MESSAGE_EVENT},
    )
    return parts


def _stored_message_responses(part: Any) -> list[AgentLabStoredMessageResponse]:
    metadata = part.extra_metadata if isinstance(part.extra_metadata, dict) else {}
    raw_responses = metadata.get("responses")
    if not isinstance(raw_responses, list):
        return []
    return [AgentLabStoredMessageResponse.model_validate(item) for item in raw_responses]


def _stored_message_id(part: Any) -> str:
    metadata = part.extra_metadata if isinstance(part.extra_metadata, dict) else {}
    message_id = metadata.get("message_id")
    return str(message_id or part.id)


async def _replace_seeded_message_responses(
    message_parts: list[Any],
    responses: list[AgentLabStoredMessageResponse],
) -> None:
    if not message_parts:
        return
    part = message_parts[0]
    metadata = dict(part.extra_metadata) if isinstance(part.extra_metadata, dict) else {}
    metadata["responses"] = [_stored_message_response_payload(response) for response in responses]
    await ConversationService.add_system_event_part(
        conversation_id=part.conversation_id,
        content=part.content or "",
        part_id=part.id,
        extra_metadata=metadata,
    )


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
    payload = _agent_lab_payload(conversation)
    return {
        AGENT_LAB_METADATA_KEY: {
            **payload,
            AGENT_LAB_CANDIDATES_KEY: [_stored_candidate_payload(candidate) for candidate in candidates],
        }
    }


def _proposal_with_effective_config(
    proposal: AgentLabProposal,
    effective_config: AgentLabEffectiveConfig,
) -> AgentLabProposal:
    """Keep stored change values equal to the validated runtime config."""
    effective_values = dict(effective_config.runtime_overrides)
    for path in (
        AgentLabChangePath.SELECTED_TOOLS,
        AgentLabChangePath.SKILLS,
        AgentLabChangePath.ARTIFACTS,
        AgentLabChangePath.PROMPT_BLOCKS,
        AgentLabChangePath.PROMPT_BLOCK_REMOVALS,
    ):
        value = getattr(effective_config, path.value)
        if value is not None:
            effective_values[path.value] = value

    if any(change.path is AgentLabChangePath.REASONING_EFFORT for change in proposal.changes):
        # Proposals express reasoning as the effort they were made with; the resolved config carries it as
        # ``reasoning``, which validation produced from that same effort.
        runtime = {key: value for key, value in effective_config.runtime_overrides.items() if key != "reasoning"}
        runtime["reasoning_effort"] = proposal.effective_config.runtime_overrides["reasoning_effort"]
        effective_config = effective_config.model_copy(update={"runtime_overrides": runtime})
        effective_values["reasoning_effort"] = runtime["reasoning_effort"]
    missing_paths = [change.path.value for change in proposal.changes if change.path.value not in effective_values]
    if missing_paths:
        raise ValueError(f"Effective Agent Lab configuration is missing changed paths: {missing_paths}")
    changes = [change.model_copy(update={"value": effective_values[change.path.value]}) for change in proposal.changes]
    return proposal.model_copy(update={"changes": changes, "effective_config": effective_config})


async def _agent_lab_session_response(conversation: ConversationData) -> AgentLabSession:
    candidates = _stored_candidates(conversation)
    db = await get_database()
    assignments_by_agent_id = await get_active_agent_tool_counts(
        db,
        [candidate.agent_id for candidate in candidates],
    )
    available_agent_ids = await _available_agent_lab_agent_ids()
    messages, messages_has_more = await _session_messages(conversation.id, candidates)
    result = _conversation_to_session(
        conversation,
        assignments_by_agent_id,
        messages,
        messages_has_more=messages_has_more,
        available_agent_ids=available_agent_ids,
    )
    if result.evaluation_source is not None:
        from framework.services.evaluation_run_service import EvaluationRunService

        result.evaluation_runs = await EvaluationRunService.list_lab_evaluations(session_id=conversation.id)
        if not result.evaluation_source.baseline_configuration_verified:
            result.execution_issues.append(
                "The original run has no saved agent configuration. "
                "New comparisons check for changes from this Lab session; "
                "they cannot verify the original agent configuration."
            )
        if result.source_conversation_id:
            from framework.security.redaction import redact_text, redact_value

            parts = await ConversationService.get_conversation_parts(result.source_conversation_id, limit=None)
            for part in parts:
                if part.part_type != "tool_response":
                    continue
                error = part.error_info or (
                    part.output_data.get("error") if isinstance(part.output_data, dict) else None
                )
                if error:
                    result.execution_issues.append(
                        redact_text(f"{part.tool_name}: {redact_value(error)}", max_chars=500)
                    )
        result.created_agents = await _created_agents_for_session(conversation.id)
    return result


async def _created_agents_for_session(session_id: str) -> list[AgentLabCreatedAgent]:
    from sqlalchemy import select

    from framework.database.connection import get_async_session
    from framework.database.migration_models import Agent as AgentRow

    async with get_async_session() as session:
        agents = (
            (
                await session.execute(
                    select(AgentRow)
                    .where(
                        AgentRow.extra_metadata["agent_lab_origin"]["session_id"].as_string() == session_id,
                        AgentRow.is_active.is_(True),
                    )
                    .order_by(AgentRow.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
    return [
        AgentLabCreatedAgent(
            agent_id=agent.id,
            name=agent.name,
            description=agent.description,
            candidate_id=agent.extra_metadata["agent_lab_origin"]["candidate_id"],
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
) -> AgentLabMessage:
    has_observed_response = any(response.observed for response in stored_responses)
    await ConversationService.add_system_event_part(
        conversation_id=session_id,
        content=prompt,
        part_id=message_id,
        extra_metadata={
            _AGENT_LAB_EVENT_KEY: _AGENT_LAB_MESSAGE_EVENT,
            "message_id": message_id,
            "responses": [_stored_message_response_payload(response) for response in stored_responses],
            **({"attachments": [item.model_dump() for item in attachments]} if attachments else {}),
        },
    )
    return AgentLabMessage(
        id=message_id,
        prompt=prompt,
        attachments=attachments or [],
        created_at=_iso(datetime.now(timezone.utc)),
        responses=[
            AgentLabMessageResponse(
                **response.model_dump(),
                status=("completed" if response.observed else "idle" if has_observed_response else "dispatch_pending"),
            )
            for response in stored_responses
        ],
    )


def _source_response_request_snapshot(trace: dict[str, Any], call_id: str | None) -> dict[str, Any]:
    successful = [
        call
        for call in trace.get("calls", [])
        if isinstance(call, dict)
        and call_id is not None
        and call.get("call_id") == call_id
        and isinstance(call.get("usage"), dict)
        and call["usage"].get("success") is True
    ]
    selected = successful[0] if len(successful) == 1 else None
    if len(successful) > 1:
        try:
            dates = [datetime.fromisoformat(call["usage"]["created_at"]) for call in successful]
            if all(date.tzinfo is not None for date in dates) and dates.count(max(dates)) == 1:
                # A tool-using root response has several provider requests. Its final
                # successful request owns the answer; earlier requests remain in the trace.
                selected = successful[dates.index(max(dates))]
        except (KeyError, TypeError, ValueError):
            pass
    if selected is None or not isinstance(selected.get("request_snapshot"), dict):
        raise HTTPException(409, "The source response request snapshot is unavailable or ambiguous")
    return selected["request_snapshot"]


async def _build_agent_lab_recommendation_evidence(
    *,
    conversation: ConversationData,
    feedback: AgentLabFeedback,
    current_user: AuthenticatedPrincipal,
) -> AgentLabEvidenceSnapshot:
    payload = _agent_lab_payload(conversation)
    raw_seed = payload.get("source_seed")
    if not isinstance(raw_seed, dict):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Automatic recommendations require a Lab session seeded from an original response",
        )
    seed = AgentLabSeedAudit.model_validate(raw_seed)
    source_conversation = await ConversationService.get_conversation(seed.source_conversation_id)
    if source_conversation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source conversation not found")
    if not await is_tenant_admin_principal(current_user, detail="Tenant admin permission required"):
        await require_conversation_access(source_conversation.id, current_user.user_id, required_access_level="viewer")
    source_agent_id = source_conversation.agent_id or seed.source_agent_id
    tenant_id = getattr(current_user, "tenant_name", None)
    if not isinstance(tenant_id, str) or not tenant_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tenant context is required")
    db = await get_database()
    source_agent = await db.get_agent(source_agent_id)
    if source_agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source agent not found")

    source_user_part = await ConversationService.get_conversation_part(
        seed.source_user_part_id,
        conversation_id=source_conversation.id,
    )
    source_assistant_part = await ConversationService.get_conversation_part(
        seed.source_assistant_part_id,
        conversation_id=source_conversation.id,
    )
    if source_user_part is None or source_user_part.part_type != "user":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="The source user message is unavailable")
    if source_assistant_part is None or source_assistant_part.part_type != AGENT_TEXT_PART_TYPE:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="The source assistant response is unavailable")

    source_trace = await get_conversation_trace(source_conversation.id)
    source_call_id = getattr(source_assistant_part, "call_id", None)
    observed_request_snapshot = _source_response_request_snapshot(source_trace, source_call_id)
    source_trace["execution_metrics"] = [
        metric.model_dump(mode="json")
        for metric in await ExecutionService.get_conversation_metrics(source_conversation.id)
    ]

    source_parts = await ConversationService.get_conversation_parts(
        source_conversation.id,
        limit=None,
    )
    source_parts_by_id = {part.id: part for part in source_parts}
    source_parts_by_id[source_user_part.id] = source_user_part
    source_parts_by_id[source_assistant_part.id] = source_assistant_part
    canonical_source_parts = await expand_visible_citation_parts(
        list(source_parts_by_id.values()), surface="agent_lab_evidence"
    )
    source_parts_by_id = {part.id: part for part in canonical_source_parts}
    source_assistant_part = source_parts_by_id[source_assistant_part.id]
    evidence_messages: list[dict[str, Any]] = []
    for part in sorted(source_parts_by_id.values(), key=lambda item: item.seq):
        if part.part_type not in {"user", AGENT_TEXT_PART_TYPE, "tool_response"}:
            continue
        if part.part_type == "user":
            role = "user"
            content = part.content or ""
        elif part.part_type == AGENT_TEXT_PART_TYPE:
            role = "assistant"
            content = part.content or ""
        else:
            role = "tool"
            content = json.dumps(part.output_data or part.error_info or {}, ensure_ascii=False)
        evidence_messages.append(
            {
                "role": role,
                "content": content,
                "part_id": part.id,
                "focus": (
                    "user"
                    if part.id == seed.source_user_part_id
                    else "assistant"
                    if part.id == seed.source_assistant_part_id
                    else None
                ),
            }
        )

    tool_assignments = await get_active_agent_tool_assignments(db, [source_agent_id])
    source_tool_assignment = tool_assignments.get(source_agent_id)
    source_tool_ids = list(source_tool_assignment.tool_ids) if source_tool_assignment is not None else []
    tool_catalog = await ToolService.list_tools_by_ids(source_tool_ids)
    tool_catalog.sort(key=lambda tool: tool.created_at, reverse=True)
    tool_options = []
    for tool in tool_catalog:
        tool_options.append(
            {
                "id": tool.id,
                "name": tool.name,
                "description": tool.description,
                "source": str(tool.source),
                "definition": _agent_lab_tool_definition(tool),
            }
        )
    resource_catalog = await get_agent_lab_resource_options(db, source_agent_id)
    skill_options = [
        {
            "id": str(skill.get("id")),
            "name": str(skill.get("name")),
            "description": skill.get("description") or "",
            "body": skill.get("body") or "",
            "tags": skill.get("tags") or [],
            "required_tools": skill.get("required_tools") or [],
        }
        for skill in resource_catalog.skills
        if skill.get("name")
    ]
    artifact_options = [
        {
            "id": str(artifact.get("id")),
            "name": str(artifact.get("name")),
            "description": artifact.get("description") or "",
            "body": artifact.get("body") or "",
            "label": artifact.get("label") or "",
        }
        for artifact in resource_catalog.artifacts
        if artifact.get("name")
    ]
    prompt_config_service = await get_prompt_config_service()
    source_prompt_config = await prompt_config_service.get_effective_prompt_config(
        agent_id=source_agent_id,
        user_id=current_user.user_id,
    )
    source_prompt_block_ids = list(source_prompt_config.get("block_ids") or []) if source_prompt_config else []
    prompt_catalog = await load_agent_prompt_block_catalog(
        source_agent.name,
        owner_agent_id=source_agent_id,
        role=ExecutionType.AGENT,
    )
    prompt_block_options = [
        {
            **block.model_dump(mode="json"),
            "selected": block.id in source_prompt_block_ids,
        }
        for block in prompt_catalog
    ]

    available_models = sorted(model["id"] for model in await tenant_model_payloads(current_user) if model["available"])
    if not available_models:
        raise HTTPException(
            409, "No accessible models are available for recommendations. Check model access and retry."
        )
    model_details = {}
    for model_id in available_models:
        spec = get_model_spec(model_id)
        if spec is None:
            continue
        model_details[model_id] = {
            "provider": spec.provider,
            "description": spec.description,
            "context_window": spec.context_window,
            "max_tokens": spec.max_tokens,
            "default_temperature": spec.default_temperature,
            "min_temperature": spec.min_temperature,
            "max_temperature": spec.max_temperature,
            "supports_top_p": spec.supports_top_p,
            "supported_sampling_parameters": sorted(spec.supported_sampling_params),
            "supported_reasoning_efforts": supported_reasoning_efforts_payload(spec.reasoning),
            "supports_tools": spec.supports_tools,
            "supports_json_object_response_format": spec.supports_json_object_response_format,
            "supports_json_schema_response_format": spec.supports_json_schema_response_format,
            "cost_per_1k_tokens": spec.cost_per_1k_tokens,
        }
    current_agent_config = source_agent.model_dump(mode="json", exclude_none=True)
    # Evaluation recommendations must inherit the exact original execution, not
    # the agent catalog defaults which may since have changed.
    evaluation_source = payload.get("evaluation_source")
    evidence_llm_config = dict(current_agent_config.get("llm_config", {}))
    if isinstance(evaluation_source, dict):
        evidence_llm_config = {**evidence_llm_config, **evaluation_source["runtime_overrides"]}
    current_agent_config["llm_config"] = evidence_llm_config
    current_agent_config.update(
        {
            "prompt_configuration": {
                "block_ids": source_prompt_block_ids,
                "custom_instructions": source_prompt_config.get("custom_instructions")
                if source_prompt_config
                else None,
            },
            "resource_assignments": {
                "tool_ids": source_tool_ids,
                "skill_ids": sorted(resource_catalog.skill_ids),
                "artifact_ids": sorted(resource_catalog.artifact_ids),
            },
        }
    )
    try:
        return build_evidence_snapshot(
            session_id=conversation.id,
            source_conversation_id=source_conversation.id,
            source_agent_id=source_agent_id,
            source_agent_name=source_agent.name,
            source_user_part_id=seed.source_user_part_id,
            source_assistant_part_id=seed.source_assistant_part_id,
            source_assistant_call_id=getattr(source_assistant_part, "call_id", None),
            current_agent_config=current_agent_config,
            evaluation_context=payload.get("evaluation_source"),
            source_trace=source_trace,
            observed_request_snapshot=observed_request_snapshot,
            feedback=feedback,
            messages=evidence_messages,
            available_options={
                "models": available_models,
                "model_details": model_details,
                "tools": tool_options,
                "skills": skill_options,
                "artifacts": artifact_options,
                "prompt_blocks": prompt_block_options,
            },
        )
    except AgentLabEvidenceTooLarge as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc


@dataclass(frozen=True)
class AgentLabResolutionContext:
    source_agent: AgentConfig
    tool_ids: set[str]
    skill_ids: set[str]
    artifact_ids: set[str]


async def _load_agent_lab_resolution_context(db: Any, agent_id: str) -> AgentLabResolutionContext:
    source_agent = await db.get_agent(agent_id)
    if source_agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source agent not found")
    assignments = await get_active_agent_tool_assignments(db, [agent_id])
    skill_ids, artifact_ids = await get_agent_lab_available_resource_ids(
        db,
        agent_id,
        include_skills=True,
        include_artifacts=True,
    )
    return AgentLabResolutionContext(
        source_agent=source_agent,
        tool_ids=set(assignments[agent_id].tool_ids) if agent_id in assignments else set(),
        skill_ids=skill_ids,
        artifact_ids=artifact_ids,
    )


async def _resolve_agent_lab_effective_config(
    config: AgentLabEffectiveConfig,
    *,
    db: Any,
    agent_id: str,
    tenant_id: str,
    principal: AuthenticatedPrincipal,
    runtime_defaults: dict[str, Any] | None = None,
    context: AgentLabResolutionContext | None = None,
    allow_model_fallback: bool = False,
) -> AgentLabEffectiveConfig:
    """Validate one recommendation against the current agent and tenant policy."""
    try:
        runtime_overrides = AgentRuntimeOverrides.model_validate(
            reasoning_effort_as_reasoning(config.runtime_overrides)
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Recommendation runtime settings are invalid: {exc}",
        ) from exc

    if context is None:
        context = await _load_agent_lab_resolution_context(db, agent_id)

    def resolve_values(
        values: list[str] | None,
        label: str,
        allowed_ids: set[str],
    ) -> list[str] | None:
        if values is None:
            return None

        missing = [value for value in values if value not in allowed_ids]
        if missing:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Recommendation references unknown {label}: {sorted(set(missing))}",
            )
        if len(values) != len(set(values)):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Recommendation contains duplicate {label} assignments",
            )
        return list(values)

    selected_tools = resolve_values(config.selected_tools, "tools", context.tool_ids)
    selected_skills = resolve_values(config.skills, "skills", context.skill_ids)
    selected_artifacts = resolve_values(config.artifacts, "artifacts", context.artifact_ids)

    # Derived playbooks/outputs and run scopes must compose under the same
    # dependency graph the run uses; an incomplete selection fails here.
    from framework.services.runtime_resource_catalog import runtime_resource_catalog

    selected_tool_ids = context.tool_ids if selected_tools is None else set(selected_tools)
    try:
        await runtime_resource_catalog(
            db=db,
            agent_id=agent_id,
            skill_scope=selected_skills,
            artifact_scope=selected_artifacts,
            tool_names=frozenset(tool.name for tool in await ToolService.list_tools_by_ids(sorted(selected_tool_ids))),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

    source_llm_config = dict(
        runtime_defaults if runtime_defaults is not None else context.source_agent.llm_config or {}
    )
    requested_model = runtime_overrides.model or source_llm_config.get("model")
    effective_response_format = (
        runtime_overrides.response_format
        if runtime_overrides.response_format is not None
        else source_llm_config.get("response_format")
    )
    require_json_schema = (
        isinstance(effective_response_format, dict) and effective_response_format.get("type") == "json_schema"
    )
    require_json_object = (
        isinstance(effective_response_format, dict) and effective_response_format.get("type") == "json_object"
    )
    require_tools = bool(selected_tools if selected_tools is not None else context.tool_ids)
    try:
        resolved_model = await resolve_tenant_model(
            tenant_id,
            requested_model,
            task="the Agent Lab configuration",
            principal=principal,
            allow_fallback=allow_model_fallback,
            require_tools=require_tools,
            require_json_object=require_json_object,
            require_json_schema=require_json_schema,
        )
    except TenantModelPolicyError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    if runtime_overrides.model is not None:
        runtime_overrides = runtime_overrides.model_copy(update={"model": resolved_model.model})

    merged_llm_config = merge_inherited_llm_config(
        source_llm_config,
        {
            "model": resolved_model.model,
            **{
                key: value
                for key, value in runtime_overrides.model_dump(exclude_none=True).items()
                if key in LLM_CONFIG_KEYS
            },
        },
    )
    try:
        build_llm_config(merged_llm_config, field_name="Agent Lab runtime settings")
        LLMGenerationConfig.model_validate(
            {key: value for key, value in merged_llm_config.items() if key != "response_format"}
        )
    except ReasoningNotSupportedError:
        raise
    except ValueError as exc:
        if isinstance(exc, ValidationError):
            reasoning_error = next(
                (
                    error.get("ctx", {}).get("error")
                    for error in exc.errors(include_url=False)
                    if isinstance(error.get("ctx", {}).get("error"), ReasoningNotSupportedError)
                ),
                None,
            )
            if reasoning_error is not None:
                raise reasoning_error from exc
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "These settings cannot run: "
                + (
                    exc.errors(include_url=False)[0]["msg"].removeprefix("Value error, ")
                    if isinstance(exc, ValidationError)
                    else str(exc)
                )
            ),
        ) from exc

    try:
        prompt_blocks = (
            [InlinePromptBlock.model_validate(block).model_dump(exclude_none=True) for block in config.prompt_blocks]
            if config.prompt_blocks is not None
            else None
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "This recommendation has incompatible instruction settings. "
                "Generate new recommendations or edit its prompt blocks."
            ),
        ) from exc

    return config.model_copy(
        update={
            "runtime_overrides": runtime_overrides.model_dump(exclude_none=True),
            "selected_tools": selected_tools,
            "skills": selected_skills,
            "artifacts": selected_artifacts,
            "prompt_blocks": prompt_blocks,
            "prompt_block_removals": config.prompt_block_removals,
        }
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


def _recommendation_in_progress_error(attempt_id: str) -> ApiError:
    return ApiError(
        status.HTTP_409_CONFLICT,
        "agent_lab_recommendation_in_progress",
        "Recommendations are already being generated",
        {"attempt_id": attempt_id},
    )


@router.post(
    "/sessions/{session_id}/recommendations",
    response_model=AgentLabSession,
    status_code=status.HTTP_202_ACCEPTED,
    responses=api_error_responses(409),
)
async def generate_agent_lab_recommendations(
    request: AgentLabRecommendationRequest,
    http_request: Request,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    conversation = await _require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
    await _require_writable_agent_lab_session(conversation)
    tenant_id = getattr(current_user, "tenant_name", None)
    if not isinstance(tenant_id, str) or not tenant_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tenant context is required")
    auto = agent_lab_auto_state(conversation)
    if auto.attempt is not None and auto.attempt.status in {"queued", "processing"}:
        if not auto.attempt.job_id or not await expire_agent_lab_recommendation_if_stale(auto.attempt.job_id):
            raise _recommendation_in_progress_error(auto.attempt.id)
        previous_auto = auto
        auto = auto.model_copy(
            update={
                "attempt": auto.attempt.model_copy(
                    update={
                        "status": "failed",
                        "error": "Recommendation generation timed out before completion",
                    }
                ),
                "proposals": [],
            }
        )
        conversation = await _update_agent_lab_auto(conversation, auto, expected_auto=previous_auto)
    execution_principal = await get_execution_principal(http_request, current_user)
    current_user = execution_principal
    funding = execution_principal.runtime_budget_context
    if funding is None:
        raise HTTPException(409, "Recommendation generation requires the caller's trusted budget context")
    snapshot = await _build_agent_lab_recommendation_evidence(
        conversation=conversation,
        feedback=request.feedback,
        current_user=current_user,
    )
    attempt_id = f"labrec_{uuid.uuid4().hex}"
    evidence_part_id = f"labrec_evidence_{attempt_id}"
    job_id = recommendation_job_id(attempt_id)
    retry_of_attempt_id = auto.attempt.id if auto.attempt is not None and auto.attempt.status == "failed" else None
    queued_auto = auto.model_copy(
        update={
            "mode": "auto",
            "feedback": request.feedback,
            "attempt": AgentLabRecommendationAttempt(
                id=attempt_id,
                job_id=job_id,
                status="queued",
                retry_of_attempt_id=retry_of_attempt_id,
            ),
            "proposals": [],
        }
    )
    updated: ConversationData | None = None
    try:
        await ConversationService.add_system_event_part(
            conversation_id=session_id,
            content=snapshot.model_dump_json(),
            part_id=evidence_part_id,
            extra_metadata={
                _AGENT_LAB_EVENT_KEY: "recommendation_evidence",
                "attempt_id": attempt_id,
                "source_conversation_id": snapshot.source_conversation_id,
            },
        )
        try:
            updated = await _update_agent_lab_auto(conversation, queued_auto, expected_auto=auto)
        except HTTPException as exc:
            if exc.status_code == status.HTTP_409_CONFLICT:
                latest = await _require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
                latest_attempt = agent_lab_auto_state(latest).attempt
                if latest_attempt is not None and latest_attempt.status in {"queued", "processing"}:
                    raise _recommendation_in_progress_error(latest_attempt.id) from exc
            raise
        await enqueue_agent_lab_recommendation(
            session_id=session_id,
            attempt_id=attempt_id,
            evidence_part_id=evidence_part_id,
            user_id=current_user.user_id,
            tenant_id=tenant_id,
            budget_context=funding,
            model_policy_overlay=capture_runtime_model_policy_overlay(current_user),
        )
    except Exception:
        if updated is not None:
            failed_auto = queued_auto.model_copy(
                update={
                    "attempt": queued_auto.attempt.model_copy(
                        update={"status": "failed", "error": "Recommendation job could not be queued"}
                    )
                }
            )
            try:
                await _update_agent_lab_auto(updated, failed_auto, expected_auto=queued_auto)
            except Exception:  # noqa: BLE001 - preserve the queue failure while still removing evidence below.
                logger.exception(
                    "Failed to publish Agent Lab recommendation queue failure",
                    extra={"session_id": session_id},
                )
        await remove_agent_lab_recommendation_evidence(session_id, evidence_part_id, job_id)
        raise
    return await _agent_lab_session_response(updated)


@router.get(
    "/sessions/{session_id}/recommendations",
    response_model=AgentLabAutoState,
)
async def get_agent_lab_recommendation_state(
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabAutoState:
    conversation = await _require_agent_lab_session(session_id, current_user.user_id, access_level="viewer")
    return agent_lab_auto_state(conversation)


def _recommendation_by_id(auto: AgentLabAutoState, proposal_id: str) -> AgentLabStoredProposal:
    stored = next((item for item in auto.proposals if item.proposal.id == proposal_id), None)
    if stored is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Recommendation '{proposal_id}' not found")
    return stored


async def _update_agent_lab_auto(
    conversation: ConversationData,
    auto: AgentLabAutoState,
    *,
    expected_auto: AgentLabAutoState | None = None,
) -> ConversationData:
    try:
        return await update_agent_lab_auto_state(
            conversation,
            auto,
            expected_auto=expected_auto,
        )
    except ValueError as exc:
        if expected_auto is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This recommendation changed; reload and try again",
            ) from exc
        raise


@router.patch(
    "/sessions/{session_id}/recommendations/proposals/{proposal_id}",
    response_model=AgentLabSession,
)
async def update_agent_lab_recommendation(
    request: AgentLabProposalUpdateRequest,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    proposal_id: str = Path(..., description="Agent Lab proposal ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    conversation = await _require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
    await _require_writable_agent_lab_session(conversation)
    auto = agent_lab_auto_state(conversation)
    stored = _recommendation_by_id(auto, proposal_id)
    if stored.status in {"approved", "rejected"}:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This recommendation can no longer be edited")
    if stored.revision != request.revision:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This recommendation changed; reload and try again",
        )
    if request.proposal.id != proposal_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Proposal id does not match the route",
        )
    next_proposals = [
        item.model_copy(update={"proposal": request.proposal, "status": "edited", "revision": item.revision + 1})
        if item.proposal.id == proposal_id
        else item
        for item in auto.proposals
    ]
    updated = await _update_agent_lab_auto(
        conversation,
        auto.model_copy(update={"proposals": next_proposals}),
        expected_auto=auto,
    )
    return await _agent_lab_session_response(updated)


@router.post(
    "/sessions/{session_id}/recommendations/proposals/{proposal_id}/reject",
    response_model=AgentLabSession,
)
async def reject_agent_lab_recommendation(
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    proposal_id: str = Path(..., description="Agent Lab proposal ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    conversation = await _require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
    await _require_writable_agent_lab_session(conversation)
    auto = agent_lab_auto_state(conversation)
    stored = _recommendation_by_id(auto, proposal_id)
    if stored.status == "approved":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An approved recommendation cannot be rejected",
        )
    next_proposals = [
        item.model_copy(update={"status": "rejected"}) if item.proposal.id == proposal_id else item
        for item in auto.proposals
    ]
    updated = await _update_agent_lab_auto(
        conversation,
        auto.model_copy(update={"proposals": next_proposals}),
        expected_auto=auto,
    )
    return await _agent_lab_session_response(updated)


@router.post(
    "/sessions/{session_id}/recommendations/proposals/{proposal_id}/approve",
    response_model=AgentLabSession,
)
async def approve_agent_lab_recommendation(
    http_request: Request,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    proposal_id: str = Path(..., description="Agent Lab proposal ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    current_user = await get_execution_principal(http_request, current_user)
    conversation = await _require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
    await _require_writable_agent_lab_session(conversation)
    payload = _agent_lab_payload(conversation)
    auto = agent_lab_auto_state(conversation)
    stored_proposal = _recommendation_by_id(auto, proposal_id)
    if stored_proposal.status == "approved":
        return await _agent_lab_session_response(conversation)
    if stored_proposal.status == "rejected":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A rejected recommendation cannot be approved")
    candidates = _stored_candidates(conversation)
    if len(candidates) >= _MAX_CANDIDATES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Agent Lab supports at most {_MAX_CANDIDATES} candidates",
        )
    source_seed = AgentLabSeedAudit.model_validate(payload.get("source_seed") or {})
    resolved_source_candidates = await _resolve_candidates([source_seed.source_agent_id])
    source_catalog_candidate = next(
        (candidate for candidate in resolved_source_candidates if candidate.agent_id == source_seed.source_agent_id),
        None,
    )
    if source_catalog_candidate is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="The source agent is no longer available")
    next_candidate = _candidate_with_next_slot_id(source_catalog_candidate, candidates)
    db = await get_database()
    effective_config = await _resolve_agent_lab_effective_config(
        stored_proposal.proposal.effective_config,
        db=db,
        agent_id=source_seed.source_agent_id,
        tenant_id=getattr(current_user, "tenant_name", ""),
        principal=current_user,
        runtime_defaults=payload.get("evaluation_source", {}).get("runtime_overrides"),
    )
    runtime_overrides = AgentRuntimeOverrides.model_validate(effective_config.runtime_overrides)
    next_candidate = next_candidate.model_copy(update={"runtime_overrides": runtime_overrides})
    approved_proposals = [
        item.model_copy(
            update={
                "status": "approved",
                "approved_candidate_id": next_candidate.id,
                "proposal": _proposal_with_effective_config(item.proposal, effective_config),
            }
        )
        if item.proposal.id == proposal_id
        else item
        for item in auto.proposals
    ]
    approved_auto = auto.model_copy(update={"proposals": approved_proposals})
    message_parts = await _session_message_parts_for_mutation(session_id)
    if not message_parts:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="The seeded Lab response is unavailable")
    message_part = message_parts[0]
    existing_message_responses = _stored_message_responses(message_part)
    candidate_origin_id = f"{AGENT_LAB_METADATA_KEY}:recommendation:{session_id}:{proposal_id}"
    candidate_conversation_id = f"conv_{uuid.uuid5(uuid.NAMESPACE_URL, candidate_origin_id).hex[:12]}"
    experiment_candidate = AgentLabExperimentCandidate(
        **_stored_candidate_payload(next_candidate),
        conversation_id=candidate_conversation_id,
    )
    response = AgentLabStoredMessageResponse(
        candidate_id=experiment_candidate.id,
        message_id=f"{_stored_message_id(message_part)}_{len(existing_message_responses)}",
        runtime_overrides=runtime_overrides,
        effective_config=effective_config,
    )
    next_candidates = [*candidates, experiment_candidate]
    next_message_responses = [*existing_message_responses, response]
    session_metadata = {
        **conversation.metadata,
        AGENT_LAB_METADATA_KEY: {
            **payload,
            AGENT_LAB_CANDIDATES_KEY: [_stored_candidate_payload(candidate) for candidate in next_candidates],
            "auto": approved_auto.model_dump(exclude_none=True),
        },
    }
    try:
        approval_result = await ConversationService.commit_agent_lab_recommendation_approval(
            session_id=session_id,
            owner_user_id=current_user.user_id,
            agent_id=next_candidate.agent_id,
            child_id=candidate_conversation_id,
            child_title=f"{conversation.title or _DEFAULT_AGENT_LAB_TITLE} - {next_candidate.display_name}",
            child_origin_id=candidate_origin_id,
            child_metadata={
                AGENT_LAB_METADATA_KEY: {
                    AGENT_LAB_EXPERIMENT_ID_KEY: session_id,
                    AGENT_LAB_CANDIDATE_ID_KEY: next_candidate.id,
                }
            },
            session_metadata=session_metadata,
            expected_agent_lab_metadata=payload,
            message_id=message_part.id,
            message_responses=[_stored_message_response_payload(item) for item in next_message_responses],
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if approval_result is None:
        latest = await _require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
        latest_auto = agent_lab_auto_state(latest)
        latest_proposal = _recommendation_by_id(latest_auto, proposal_id)
        if latest_proposal.status == "approved":
            return await _agent_lab_session_response(latest)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="The Agent Lab recommendation changed")
    updated, _candidate_conversation = approval_result
    return await _agent_lab_session_response(updated)


@router.post(
    "/sessions/{session_id}/messages/{message_id}/responses/{candidate_id}/promote",
    response_model=AgentLabPromotedAgent,
    status_code=status.HTTP_201_CREATED,
)
async def promote_agent_lab_response(
    request: AgentLabPromotionRequest,
    http_request: Request,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    message_id: str = Path(..., description="Agent Lab message ID"),
    candidate_id: str = Path(..., description="Agent Lab candidate ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabPromotedAgent:
    await bind_knowledge_base_scope_authority(http_request, current_user)
    current_user = await get_execution_principal(http_request, current_user)
    conversation = await _require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
    await _require_writable_agent_lab_session(conversation)
    part = await ConversationService.get_conversation_part(message_id, conversation_id=session_id)
    if part is None or not isinstance(part.extra_metadata, dict):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent Lab message not found")
    responses = _stored_message_responses(part)
    response = next((item for item in responses if item.candidate_id == candidate_id), None)
    if response is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent Lab response not found")
    if response.observed:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="The original response cannot be promoted")
    candidate = next((item for item in _stored_candidates(conversation) if item.id == candidate_id), None)
    if candidate is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent Lab candidate not found")
    evaluated_runtime = None
    if request.evaluation_run_id is not None and "evaluation_source" not in _agent_lab_payload(conversation):
        raise HTTPException(status_code=409, detail="This Lab session has no evaluation configuration to select")
    if "evaluation_source" in _agent_lab_payload(conversation):
        from app.endpoints.agent_lab_evaluations import require_evaluated_lab_winner

        evaluated_runtime = await require_evaluated_lab_winner(
            conversation,
            candidate_id,
            response,
            evaluation_run_id=request.evaluation_run_id,
            candidate_position=request.candidate_position,
        )
    else:
        runs = await ConversationService.list_runs(
            candidate.conversation_id, message_ids=(response.message_id,), limit=1
        )
        if not runs or runs[0].status != "completed":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Only a completed candidate response can be promoted",
            )
    effective_config = response.effective_config
    if evaluated_runtime is not None:
        from app.endpoints.agent_lab_evaluations import _execution_config

        _, _, evaluated_overrides = _execution_config(
            EvaluationLabSource.model_validate(_agent_lab_payload(conversation)["evaluation_source"]),
            response,
        )
        effective_config = AgentLabEffectiveConfig(
            **{
                key: value
                for key, value in evaluated_overrides.items()
                if key in AgentLabEffectiveConfig.model_fields and key != "runtime_overrides"
            },
        )
    return await _create_improved_agent(
        source_agent_id=candidate.agent_id,
        parent_agent_id=candidate.parent_agent_id or candidate.agent_id,
        name=request.name,
        description=request.description,
        current_user=current_user,
        effective_config=effective_config,
        runtime_overrides=response.runtime_overrides.model_dump(exclude_none=True)
        if response.runtime_overrides
        else {},
        tested_runtime={**evaluated_overrides, **evaluated_runtime.model_dump(exclude_none=True)}
        if evaluated_runtime is not None
        else None,
        source_config_fingerprint=_agent_lab_payload(conversation)["evaluation_source"]["source_config_fingerprint"]
        if evaluated_runtime is not None
        else None,
        runtime_defaults=_agent_lab_payload(conversation).get("evaluation_source", {}).get("runtime_overrides"),
        creation_metadata={"agent_lab_origin": {"session_id": session_id, "candidate_id": candidate_id}},
    )


def _evaluated_agent_runtime(model: str, reasoning: Any, overrides: dict[str, Any]) -> AgentRuntimeOverrides:
    """Reject per-call settings that canonical agent creation cannot preserve."""
    persistent_fields = (set(AgentRuntimeOverrides.model_fields) - {"reasoning_summary"}) | {
        "selected_tools",
        "skills",
        "artifacts",
        "prompt_blocks",
        "prompt_block_removals",
        "max_turns",
        "voice",
        "style",
        "verbosity",
    }
    unsupported = sorted(set(overrides) - persistent_fields)
    if unsupported:
        raise HTTPException(
            409, "These per-call settings cannot be saved as agent configuration: " + ", ".join(unsupported)
        )
    return AgentRuntimeOverrides.model_validate(
        {
            "model": model,
            "reasoning": reasoning,
            **{key: value for key, value in overrides.items() if key in AgentRuntimeOverrides.model_fields},
        }
    )


async def _create_improved_agent(
    *,
    source_agent_id: str,
    parent_agent_id: str,
    name: str,
    description: str | None,
    current_user: AuthenticatedPrincipal,
    effective_config: AgentLabEffectiveConfig | None,
    runtime_overrides: dict[str, Any],
    tested_runtime: dict[str, Any] | None,
    source_config_fingerprint: str | None,
    runtime_defaults: dict[str, Any] | None,
    creation_metadata: dict[str, Any],
    fingerprint_snapshot: bool = False,
) -> AgentLabPromotedAgent:
    """Materialize a reviewed configuration through the canonical agent creation path."""
    db = await get_database()
    source_agent = await db.get_agent(source_agent_id)
    if source_agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="The candidate agent no longer exists")
    if effective_config is not None:
        effective_config = await _resolve_agent_lab_effective_config(
            effective_config,
            db=db,
            agent_id=source_agent_id,
            tenant_id=getattr(current_user, "tenant_name", ""),
            principal=current_user,
            runtime_defaults=runtime_defaults,
        )
    assignments = await get_active_agent_tool_assignments(db, [source_agent_id])
    if effective_config is not None and effective_config.selected_tools is not None:
        tool_ids = list(effective_config.selected_tools)
    else:
        tool_ids = list(assignments.get(source_agent_id).tool_ids) if source_agent_id in assignments else []
    effective_runtime = runtime_overrides
    if effective_config is not None:
        effective_runtime = {
            **effective_runtime,
            **effective_config.runtime_overrides,
        }
    if tested_runtime is not None:
        effective_runtime = tested_runtime
    prompt_config_service = await get_prompt_config_service()
    source_prompt_config = await prompt_config_service.get_effective_prompt_config(
        agent_id=source_agent_id,
        user_id=current_user.user_id,
    )
    block_ids = source_prompt_config.get("block_ids") if isinstance(source_prompt_config, dict) else None
    block_mutations: list[dict[str, Any]] = []
    if effective_config is not None and effective_config.prompt_block_removals:
        if not isinstance(block_ids, list):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="The source agent prompt configuration is unavailable",
            )
        removals = set(effective_config.prompt_block_removals)
        missing_block_ids = sorted(removals - set(block_ids))
        if missing_block_ids:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Cannot remove unavailable prompt blocks: {missing_block_ids}",
            )
        block_ids = [block_id for block_id in block_ids if block_id not in removals]
    if effective_config is not None and effective_config.prompt_blocks:
        selected_block_ids = list(block_ids or [])
        existing_block_ids = set(selected_block_ids)
        for block in effective_config.prompt_blocks:
            inline_block = InlinePromptBlock.model_validate(block)
            if inline_block.name in existing_block_ids:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=(
                        f"Cannot promote prompt block '{inline_block.name}' because it already exists "
                        "on the source agent"
                    ),
                )
            block_mutations.append(
                {
                    "action": "create",
                    "block_id": inline_block.name,
                    "block_type": "static",
                    "body": inline_block.body,
                    "description": inline_block.description or "",
                    "message": inline_block.message,
                    "mode": inline_block.mode,
                    "scope": inline_block.scope,
                    "tags": inline_block.tags,
                    "order": inline_block.order,
                    "ttl": inline_block.ttl,
                    "available": inline_block.enabled,
                }
            )
            existing_block_ids.add(inline_block.name)
            selected_block_ids.append(inline_block.name)
        block_ids = selected_block_ids
        _, projected_rows = await prompt_config_service.preview_tenant_prompt_state(
            agent_id=source_agent_id,
            agent_name=source_agent.name,
            role=ExecutionType.SUB_AGENT,
            block_ids=selected_block_ids,
            custom_instructions=None,
            block_mutations=block_mutations,
        )
        catalog = build_prompt_block_catalog(
            agent_name=source_agent.name,
            role=ExecutionType.SUB_AGENT,
            db_prompt_blocks=projected_rows,
        )
        catalog_order = {item.id: index for index, item in enumerate(catalog)}
        block_ids = sorted(block_ids, key=lambda block_id: catalog_order.get(block_id, len(catalog_order)))
    skill_ids = (
        list(effective_config.skills) if effective_config is not None and effective_config.skills is not None else None
    )
    artifact_ids = (
        list(effective_config.artifacts)
        if effective_config is not None and effective_config.artifacts is not None
        else None
    )
    if skill_ids is None or artifact_ids is None:
        inherited = await get_agent_lab_resource_options(db, source_agent_id, include_body=False)
        if skill_ids is None:
            skill_ids = [resource["id"] for resource in inherited.skills]
        if artifact_ids is None:
            artifact_ids = [resource["id"] for resource in inherited.artifacts]
    llm_config = merge_inherited_llm_config(
        source_agent.llm_config or {},
        reasoning_effort_as_reasoning(
            {key: value for key, value in effective_runtime.items() if key in LLM_CONFIG_KEYS}
        ),
    )
    enable_reflection = effective_runtime.get("enable_reflection", source_agent.enable_reflection)
    memory_policy = effective_runtime.get("memory_policy", source_agent.memory_policy)
    kb_ids = list(source_agent.knowledge_bases or await db.get_knowledge_bases(source_agent_id))
    assignment_authorizer = await runtime_knowledge_base_assignment_authorizer()
    if kb_ids:
        assignment_authorization = await assignment_authorizer(kb_ids, None)
        kb_ids = [kb_id for kb_id in kb_ids if kb_id in assignment_authorization.manageable_ids]
    try:
        created = await SubAgentService.create_agent(
            user_id=current_user.user_id,
            name=name,
            description=source_agent.description if description is None else description,
            tool_ids=tool_ids,
            kb_ids=kb_ids,
            skill_ids=skill_ids,
            artifact_ids=artifact_ids,
            # A clone copies the source's guardrail instances with their settings; a promotion assigns the same
            # guardrails from the current catalog.
            guardrail_ids=[]
            if tested_runtime is not None
            else [row["slug"] for row in await db.list_agent_guardrail_instances(source_agent_id)],
            llm_config=llm_config,
            memory_policy=memory_policy,
            kb_retrieval_options=source_agent.kb_retrieval_options,
            retrieval_mode=effective_runtime.get("retrieval_mode", source_agent.retrieval_mode),
            **(
                {
                    key: effective_runtime[key]
                    for key in ("max_turns", "voice", "style", "verbosity")
                    if key in effective_runtime
                }
                if tested_runtime is not None
                else {}
            ),
            enable_reflection=enable_reflection,
            max_reflection_attempts=source_agent.max_reflection_attempts,
            reflection_model=source_agent.reflection_model,
            reflection_criteria=source_agent.reflection_criteria,
            parent_ids=[] if tested_runtime is not None else [parent_agent_id],
            block_ids=block_ids,
            block_mutations=block_mutations or None,
            creation_metadata=creation_metadata,
            authorize_kb_assignment=assignment_authorizer,
            **(
                {
                    "clone_source_agent_id": source_agent_id,
                    "clone_source_config_fingerprint": source_config_fingerprint,
                    "clone_fingerprint_snapshot": fingerprint_snapshot,
                }
                if tested_runtime is not None
                else {}
            ),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return AgentLabPromotedAgent(agent_id=created.id, name=created.name, description=created.description)


@router.get("/candidates", response_model=AgentLabCandidateListResponse)
async def list_agent_lab_candidates(
    _current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabCandidateListResponse:
    return AgentLabCandidateListResponse(candidates=await _agent_lab_candidates())


@router.get("/sessions", response_model=AgentLabSessionListResponse)
async def list_agent_lab_sessions(
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> AgentLabSessionListResponse:
    session_metadata_filter = {AGENT_LAB_METADATA_KEY: {AGENT_LAB_CANDIDATES_KEY: []}}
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
    first_prompts = await ConversationService.get_first_conversation_part_contents(
        [conversation.id for conversation in sessions],
        part_type="system_event",
        extra_metadata_contains={_AGENT_LAB_EVENT_KEY: _AGENT_LAB_MESSAGE_EVENT},
        content_limit=_TITLE_MAX_CHARS,
    )
    candidate_agent_ids = {
        candidate.agent_id for conversation in sessions for candidate in _stored_candidates(conversation)
    }
    db = await get_database()
    assignments_by_agent_id = await get_active_agent_tool_counts(db, candidate_agent_ids)
    available_agent_ids = await _available_agent_lab_agent_ids()
    response_sessions = []
    for conversation in sessions:
        response_sessions.append(
            _conversation_to_session(
                conversation,
                assignments_by_agent_id,
                available_agent_ids=available_agent_ids,
            ).model_copy(
                update={
                    "title": _agent_lab_list_title(
                        conversation,
                        first_prompts.get(conversation.id),
                    ),
                }
            )
        )
    return AgentLabSessionListResponse(
        sessions=response_sessions,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post("/sessions", response_model=AgentLabSession, status_code=status.HTTP_201_CREATED)
async def create_agent_lab_session(
    request: AgentLabCreateSessionRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    candidates = await _resolve_candidates(request.candidate_ids)
    seed = await _load_agent_lab_seed(request.seed, current_user) if request.seed is not None else None
    if seed is not None and seed.source_agent_id not in {candidate.agent_id for candidate in candidates}:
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
    candidate_title = request.title or _DEFAULT_AGENT_LAB_TITLE
    main_agent = next((candidate for candidate in candidates if candidate.kind == "agent"), None) or candidates[0]
    session = await ConversationService.create_conversation(
        owner_user_id=current_user.user_id,
        title=title,
        automatic_title=title_mode == _TITLE_MODE_AUTO,
        agent_id=main_agent.agent_id,
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata=_agent_lab_metadata(
            candidates=[],
            title_mode=title_mode,
            source_conversation_id=source_conversation_id,
            source_seed=source_seed,
        ),
    )
    experiment_candidates: list[AgentLabExperimentCandidate] = []
    created_conversation_ids = [session.id]
    seeded_message: AgentLabMessage | None = None
    try:
        candidate_results = await asyncio.gather(
            *(
                _create_agent_lab_candidate_conversation(
                    user_id=current_user.user_id,
                    title=candidate_title,
                    experiment_id=session.id,
                    candidate=candidate,
                )
                for candidate in candidates
            ),
            return_exceptions=True,
        )
        candidate_error: BaseException | None = None
        for candidate_result in candidate_results:
            if isinstance(candidate_result, BaseException):
                candidate_error = candidate_error or candidate_result
                continue
            candidate, candidate_conversation = candidate_result
            created_conversation_ids.append(candidate_conversation.id)
            experiment_candidates.append(
                AgentLabExperimentCandidate(
                    **_stored_candidate_payload(candidate),
                    conversation_id=candidate_conversation.id,
                )
            )
        if candidate_error:
            raise candidate_error

        updated = await ConversationService.update_conversation(
            session.id,
            metadata=_agent_lab_metadata(
                candidates=experiment_candidates,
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
                candidates=experiment_candidates,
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
            "candidate_ids": [candidate.id for candidate in candidates],
            "candidate_count": len(experiment_candidates),
        },
    )
    db = await get_database()
    assignments_by_agent_id = await get_active_agent_tool_counts(
        db,
        [candidate.agent_id for candidate in candidates],
    )
    available_agent_ids = await _available_agent_lab_agent_ids()
    return _conversation_to_session(
        updated,
        assignments_by_agent_id,
        messages=[seeded_message] if seed is not None and seeded_message is not None else None,
        available_agent_ids=available_agent_ids,
    )


@router.post("/sessions/{session_id}/candidates", response_model=AgentLabSession)
async def add_agent_lab_candidate(
    request: AgentLabCandidateMutationRequest,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    conversation, payload, message_parts = await _require_configurable_agent_lab_session(
        session_id,
        current_user.user_id,
    )
    candidates = _stored_candidates(conversation)
    if len(candidates) >= _MAX_CANDIDATES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Agent Lab sessions cannot contain more than {_MAX_CANDIDATES} candidates",
        )

    candidate = _candidate_with_next_slot_id((await _resolve_candidates([request.candidate_id]))[0], candidates)
    resolved_candidate, candidate_conversation = await _create_agent_lab_candidate_conversation(
        user_id=current_user.user_id,
        title=conversation.title or _DEFAULT_AGENT_LAB_TITLE,
        experiment_id=session_id,
        candidate=candidate,
    )
    experiment_candidate = AgentLabExperimentCandidate(
        **_stored_candidate_payload(resolved_candidate),
        conversation_id=candidate_conversation.id,
    )
    next_candidates = [*candidates, experiment_candidate]
    original_metadata = conversation.metadata
    has_seed_message = isinstance(payload.get("source_seed"), dict)
    original_seed_responses = (
        _stored_message_responses(message_parts[0]) if has_seed_message and message_parts else None
    )
    try:
        updated = await ConversationService.update_conversation(
            session_id,
            metadata=_candidate_change_metadata(conversation, next_candidates),
        )
        if updated is None:
            raise RuntimeError(f"Agent Lab session '{session_id}' was not updated")
        if has_seed_message and message_parts:
            stored_responses = _stored_message_responses(message_parts[0])
            stored_responses.append(
                AgentLabStoredMessageResponse(
                    candidate_id=experiment_candidate.id,
                    message_id=f"{_stored_message_id(message_parts[0])}_{len(stored_responses)}",
                )
            )
            await _replace_seeded_message_responses(message_parts, stored_responses)
    except Exception:
        await ConversationService.update_conversation(
            session_id,
            metadata={AGENT_LAB_METADATA_KEY: original_metadata.get(AGENT_LAB_METADATA_KEY, {})},
        )
        if original_seed_responses is not None:
            await _replace_seeded_message_responses(message_parts, original_seed_responses)
        await _cleanup_agent_lab_conversations([candidate_conversation.id])
        raise

    logger.info(
        f"Added Agent Lab candidate: {session_id}/{experiment_candidate.id}",
        event="agent_lab_candidate_added",
        data={"session_id": session_id, "candidate_id": experiment_candidate.id, "user_id": current_user.user_id},
    )
    return await _agent_lab_session_response(updated)


@router.patch("/sessions/{session_id}/candidates/{candidate_id}", response_model=AgentLabSession)
async def replace_agent_lab_candidate(
    request: AgentLabCandidateMutationRequest,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    candidate_id: str = Path(..., description="Agent Lab candidate slot ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    conversation, payload, message_parts = await _require_configurable_agent_lab_session(
        session_id,
        current_user.user_id,
    )
    candidates = _stored_candidates(conversation)
    candidate_index = next((index for index, candidate in enumerate(candidates) if candidate.id == candidate_id), None)
    if candidate_index is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent Lab candidate '{candidate_id}' not found in session '{session_id}'",
        )
    if _seed_candidate_id(payload, candidates) == candidate_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The original Agent Lab response is read-only",
        )

    current_candidate = candidates[candidate_index]
    requested_candidate = (await _resolve_candidates([request.candidate_id]))[0]
    next_candidate = AgentLabExperimentCandidate(
        **_stored_candidate_payload(requested_candidate),
        conversation_id=current_candidate.conversation_id,
    ).model_copy(
        update={
            "id": current_candidate.id,
            "runtime_overrides": (
                current_candidate.runtime_overrides
                if current_candidate.agent_id == requested_candidate.agent_id
                else None
            ),
        }
    )

    next_candidates = [*candidates]
    next_candidates[candidate_index] = next_candidate
    original_metadata = conversation.metadata
    original_candidate_metadata = None
    candidate_conversation = await ConversationService.get_conversation(current_candidate.conversation_id)
    if candidate_conversation is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Agent Lab candidate '{candidate_id}' conversation is unavailable",
        )
    original_candidate_metadata = candidate_conversation.metadata
    original_seed_responses = _stored_message_responses(message_parts[0]) if message_parts else None
    try:
        await ConversationService.update_conversation(
            current_candidate.conversation_id,
            agent_id=next_candidate.agent_id,
            metadata={
                AGENT_LAB_METADATA_KEY: {
                    AGENT_LAB_EXPERIMENT_ID_KEY: session_id,
                    AGENT_LAB_CANDIDATE_ID_KEY: candidate_id,
                }
            },
        )
        updated = await ConversationService.update_conversation(
            session_id,
            metadata=_candidate_change_metadata(conversation, next_candidates),
        )
        if updated is None:
            raise RuntimeError(f"Agent Lab session '{session_id}' was not updated")
        if message_parts:
            stored_responses = [
                stored_response.model_copy(
                    update={
                        "runtime_overrides": next_candidate.runtime_overrides,
                    }
                )
                if stored_response.candidate_id == candidate_id
                else stored_response
                for stored_response in _stored_message_responses(message_parts[0])
            ]
            await _replace_seeded_message_responses(message_parts, stored_responses)
    except Exception:
        await ConversationService.update_conversation(
            session_id,
            metadata={AGENT_LAB_METADATA_KEY: original_metadata.get(AGENT_LAB_METADATA_KEY, {})},
        )
        if original_candidate_metadata is not None:
            await ConversationService.update_conversation(
                current_candidate.conversation_id,
                agent_id=candidate_conversation.agent_id,
                metadata={AGENT_LAB_METADATA_KEY: original_candidate_metadata.get(AGENT_LAB_METADATA_KEY, {})},
            )
        if original_seed_responses is not None:
            await _replace_seeded_message_responses(message_parts, original_seed_responses)
        raise

    logger.info(
        f"Replaced Agent Lab candidate: {session_id}/{candidate_id}",
        event="agent_lab_candidate_replaced",
        data={
            "session_id": session_id,
            "candidate_id": candidate_id,
            "agent_id": next_candidate.agent_id,
            "user_id": current_user.user_id,
        },
    )
    return await _agent_lab_session_response(updated)


@router.delete("/sessions/{session_id}/candidates/{candidate_id}", response_model=AgentLabSession)
async def remove_agent_lab_candidate(
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    candidate_id: str = Path(..., description="Agent Lab candidate slot ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    conversation, payload, message_parts = await _require_configurable_agent_lab_session(
        session_id,
        current_user.user_id,
    )
    candidates = _stored_candidates(conversation)
    if len(candidates) <= _MIN_CANDIDATES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Agent Lab sessions must contain at least {_MIN_CANDIDATES} candidate",
        )
    candidate_index = next((index for index, candidate in enumerate(candidates) if candidate.id == candidate_id), None)
    if candidate_index is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent Lab candidate '{candidate_id}' not found in session '{session_id}'",
        )
    if _seed_candidate_id(payload, candidates) == candidate_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The original Agent Lab response is read-only",
        )
    current_candidate = candidates[candidate_index]
    next_candidates = [candidate for candidate in candidates if candidate.id != candidate_id]
    original_metadata = conversation.metadata
    original_seed_responses = _stored_message_responses(message_parts[0]) if message_parts else None
    try:
        updated = await ConversationService.update_conversation(
            session_id,
            metadata=_candidate_change_metadata(conversation, next_candidates),
        )
        if updated is None:
            raise RuntimeError(f"Agent Lab session '{session_id}' was not updated")
        if message_parts:
            stored_responses = [
                stored_response
                for stored_response in _stored_message_responses(message_parts[0])
                if stored_response.candidate_id != candidate_id
            ]
            await _replace_seeded_message_responses(
                message_parts,
                stored_responses,
            )
        deleted = await ConversationService.delete_conversation(current_candidate.conversation_id)
        if not deleted:
            raise RuntimeError(
                f"Agent Lab candidate conversation '{current_candidate.conversation_id}' was not deleted"
            )
    except Exception:
        await ConversationService.update_conversation(
            session_id,
            metadata={AGENT_LAB_METADATA_KEY: original_metadata.get(AGENT_LAB_METADATA_KEY, {})},
        )
        if original_seed_responses is not None:
            await _replace_seeded_message_responses(message_parts, original_seed_responses)
        raise

    logger.info(
        f"Removed Agent Lab candidate: {session_id}/{candidate_id}",
        event="agent_lab_candidate_removed",
        data={"session_id": session_id, "candidate_id": candidate_id, "user_id": current_user.user_id},
    )
    return await _agent_lab_session_response(updated)


@router.get("/sessions/{session_id}", response_model=AgentLabSession)
async def get_agent_lab_session(
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    conversation = await _require_agent_lab_session(session_id, current_user.user_id)
    return await _agent_lab_session_response(conversation)


@router.patch(
    "/sessions/{session_id}/candidates/{candidate_id}/overrides",
    response_model=AgentLabSession,
)
async def update_agent_lab_candidate_overrides(
    request: AgentLabUpdateCandidateOverridesRequest,
    http_request: Request,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    candidate_id: str = Path(..., description="Agent Lab candidate ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    current_user = await get_execution_principal(http_request, current_user)
    conversation = await _require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
    await _require_writable_agent_lab_session(conversation)
    payload = _agent_lab_payload(conversation)
    updated_candidates: list[AgentLabStoredCandidate] = []
    matched_candidate = False
    for candidate in _stored_candidates(conversation, payload=payload):
        if candidate.id == candidate_id:
            runtime_overrides = request.runtime_overrides
            if runtime_overrides is not None:
                llm_override_values = {
                    key: value
                    for key, value in runtime_overrides.model_dump(exclude_none=True).items()
                    if key in LLM_CONFIG_KEYS
                }
                if llm_override_values:
                    await _resolve_agent_lab_effective_config(
                        AgentLabEffectiveConfig(runtime_overrides=llm_override_values),
                        db=await get_database(),
                        agent_id=candidate.agent_id,
                        tenant_id=current_user.tenant_name,
                        principal=current_user,
                        allow_model_fallback=runtime_overrides.model is None,
                    )
            candidate = candidate.model_copy(update={"runtime_overrides": request.runtime_overrides})
            matched_candidate = True
        updated_candidates.append(candidate)
    if not matched_candidate:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent Lab candidate '{candidate_id}' not found in session '{session_id}'",
        )

    updated = await ConversationService.update_conversation(
        session_id,
        metadata={
            AGENT_LAB_METADATA_KEY: {
                **payload,
                "candidates": [_stored_candidate_payload(candidate) for candidate in updated_candidates],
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
    candidates = _stored_candidates(conversation)
    if len(candidates) > _MAX_CANDIDATES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Agent Lab sessions cannot run more than {_MAX_CANDIDATES} candidates; start a new experiment",
        )
    if not candidates:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Agent Lab message must select at least one configured run",
        )

    attachment_metadata = await gather_authorized_attachment_metadata_by_file_id(request.attachment_ids, current_user)
    attachments = [_attachment_file_metadata_response(item) for item in attachment_metadata.values()]
    message_id = f"labmsg_{uuid.uuid4().hex}"
    runtime_overrides_by_candidate_id = {candidate.id: candidate.runtime_overrides for candidate in candidates}
    stored_response_messages = [
        AgentLabStoredMessageResponse(
            candidate_id=candidate.id,
            message_id=f"{message_id}_{index}",
            runtime_overrides=runtime_overrides_by_candidate_id.get(candidate.id),
        )
        for index, candidate in enumerate(candidates)
    ]
    message = await _persist_agent_lab_message(
        session_id=session_id,
        message_id=message_id,
        prompt=request.message,
        stored_responses=stored_response_messages,
        attachments=attachments,
    )
    await _schedule_agent_lab_title_generation(
        conversation, request.message, user_id=current_user.user_id, budget_context=current_user.runtime_budget_context
    )
    logger.info(
        f"Created Agent Lab message: {message_id}",
        event="agent_lab_message_created",
        data={
            "session_id": session_id,
            "message_id": message_id,
            "user_id": current_user.user_id,
            "candidate_count": len(stored_response_messages),
        },
    )
    return AgentLabCreateMessageResponse(message=message)


@router.patch(
    "/sessions/{session_id}/messages/{message_id}/responses/{candidate_id}",
    response_model=AgentLabUpdateMessageResponse,
)
async def update_agent_lab_message_response(
    request: AgentLabUpdateMessageResponseRequest,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    message_id: str = Path(..., description="Agent Lab message ID"),
    candidate_id: str = Path(..., description="Agent Lab candidate ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabUpdateMessageResponse:
    conversation = await _require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
    await _require_writable_agent_lab_session(conversation)
    part = await ConversationService.get_conversation_part(message_id, conversation_id=session_id)
    if part is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Agent Lab message '{message_id}' not found")

    metadata = part.extra_metadata if isinstance(part.extra_metadata, dict) else {}
    if metadata.get(_AGENT_LAB_EVENT_KEY) != _AGENT_LAB_MESSAGE_EVENT:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Agent Lab message '{message_id}' not found")

    raw_responses = metadata.get("responses")
    responses = (
        [AgentLabStoredMessageResponse.model_validate(item) for item in raw_responses]
        if isinstance(raw_responses, list)
        else []
    )
    updated_responses: list[AgentLabStoredMessageResponse] = []
    updated_response: AgentLabStoredMessageResponse | None = None
    for response in responses:
        if response.candidate_id != candidate_id:
            if request.recommended is True and response.recommended:
                updated_responses.append(response.model_copy(update={"recommended": False, "recommended_reason": None}))
            else:
                updated_responses.append(response)
            continue
        if request.recommended is None:
            next_recommended = response.recommended
            next_recommended_reason = response.recommended_reason
        else:
            next_recommended = request.recommended
            next_recommended_reason = request.recommended_reason if request.recommended else None
        if response.observed and request.message_id != response.message_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The original Agent Lab response content is read-only",
            )
        updated_response = response.model_copy(
            update={
                "message_id": response.message_id if response.observed else request.message_id,
                "recommended": next_recommended,
                "recommended_reason": next_recommended_reason,
            }
        )
        updated_responses.append(updated_response)

    if updated_response is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent Lab response '{candidate_id}' not found for message '{message_id}'",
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
            "responses": [_stored_message_response_payload(response) for response in updated_responses],
        },
    )
    logger.info(
        f"Updated Agent Lab message response: {message_id}/{candidate_id}",
        event="agent_lab_message_response_updated",
        data={
            "session_id": session_id,
            "message_id": message_id,
            "candidate_id": candidate_id,
            "response_message_id": request.message_id,
            "recommended": updated_response.recommended,
            "recommended_reason_present": updated_response.recommended_reason is not None,
            "recommended_reason_characters": len(updated_response.recommended_reason or ""),
            "user_id": current_user.user_id,
        },
    )
    return AgentLabUpdateMessageResponse(response=updated_response)
