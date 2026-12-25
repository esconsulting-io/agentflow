"""Stored Agent Lab candidate records and the write-access policy shared by application entry points."""

from collections.abc import Iterable, Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_lab.conversations import (
    AGENT_LAB_CANDIDATES_KEY,
    AGENT_LAB_METADATA_KEY,
    agent_lab_candidate_experiment_id,
    is_agent_lab_session_conversation,
)
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.sub_agent import SubAgent as SubAgentBase
from agentflow_core.app.agent_lab.agent_lab_reads import list_available_agent_lab_agent_ids
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.shared import AgentRuntimeOverrides, RecordedAgentRuntimeOverrides
from agentflow_core.catalog.evaluation_config_integrity import (
    EvaluationConfigurationConflict,
    configuration_fingerprint,
    require_configuration_fingerprint,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import AGENT_LAB_ORIGIN_TYPE, ConversationData
from agentflow_core.database.proposed_assignments import proposed_setup_scope
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.evaluation_lab import EvaluationLabSource
from agentflow_core.models.candidate_config_overrides import CandidateConfigOverrides, RecordedSetup
from agentflow_core.utils.invariants import present
from agentflow_core.utils.json_types import JsonObject

AGENT_LAB_EVENT_KEY = "agent_lab_event"
AGENT_LAB_MESSAGE_EVENT = "message"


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
    setup: RecordedSetup | None = Field(
        default=None,
        description="The rows every lane of this candidate runs in place of its agent's saved ones: the evaluated "
        "candidate's setup, for the candidate a Lab session improving it starts from.",
    )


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


class AgentLabStoredMessageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_id: str
    message_id: str
    content: str = ""
    observed: bool = False
    runtime_overrides: RecordedAgentRuntimeOverrides | None = None
    effective_config: CandidateConfigOverrides | None = None
    recommended: bool = False
    recommended_reason: str | None = Field(default=None, max_length=2000)
    source_config_fingerprint: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        description="The candidate agent's configuration, as the session owner sees it, when this lane was dispatched.",
    )
    setup: RecordedSetup | None = Field(
        default=None,
        description="The tools, skills, artifact types, knowledge bases and guardrails this lane's draft adds to or "
        "removes from its agent, and the rows its run is given in place of the saved ones.",
    )


def agent_lab_payload(conversation: ConversationData) -> JsonObject:
    payload = conversation.metadata.get(AGENT_LAB_METADATA_KEY)
    if AGENT_LAB_METADATA_KEY not in conversation.metadata:
        return {}
    if not isinstance(payload, dict):
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_METADATA_INVALID,
            f"Conversation '{conversation.id}' has malformed Agent Lab metadata",
        )
    return payload


def stored_candidates(
    conversation: ConversationData,
    *,
    payload: Mapping[str, object] | None = None,
) -> list[AgentLabExperimentCandidate]:
    session_payload = payload if payload is not None else agent_lab_payload(conversation)
    raw_candidates = session_payload.get(AGENT_LAB_CANDIDATES_KEY)
    if not isinstance(raw_candidates, list):
        return []
    return [AgentLabExperimentCandidate.model_validate(item) for item in raw_candidates]


def stored_message_responses(part: Any) -> list[AgentLabStoredMessageResponse]:
    metadata = part.extra_metadata if isinstance(part.extra_metadata, dict) else {}
    raw_responses = metadata.get("responses")
    if not isinstance(raw_responses, list):
        return []
    return [AgentLabStoredMessageResponse.model_validate(item) for item in raw_responses]


def stored_attachment_ids(part: Any) -> list[str]:
    """File ids of the attachments recorded on a stored Lab prompt part."""
    return [attachment["file_id"] for attachment in part.extra_metadata.get("attachments", [])]


def internal_system_sub_agent_names() -> set[str]:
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


async def available_agent_lab_agent_ids() -> set[str]:
    return await list_available_agent_lab_agent_ids(internal_system_sub_agent_names())


async def require_writable_agent_lab_session(conversation: ConversationData) -> set[str]:
    """Reject writes to a session whose source or candidates changed; return the available candidate agent ids."""
    payload = agent_lab_payload(conversation)
    source = payload.get("evaluation_source")
    if source is not None:
        await require_source_unchanged(
            EvaluationLabSource.model_validate(source),
            payload["source_seed"]["source_agent_id"],
            present(conversation.owner_user_id, "an Agent Lab session belongs to its creator"),
        )
    available_agent_ids = await available_agent_lab_agent_ids()
    unavailable_candidates = [
        candidate.display_name
        for candidate in stored_candidates(conversation, payload=payload)
        if candidate.agent_id not in available_agent_ids
    ]
    if unavailable_candidates:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_CANDIDATE_UNAVAILABLE,
            "Agent Lab session is read-only because these candidates are no longer available: "
            f"{', '.join(unavailable_candidates)}",
        )
    return available_agent_ids


async def require_writable_agent_lab_conversation(conversation: ConversationData) -> None:
    """Apply the Agent Lab write policy to an experiment or candidate conversation."""
    if is_agent_lab_session_conversation(conversation):
        await require_writable_agent_lab_session(conversation)
        return
    experiment_id = agent_lab_candidate_experiment_id(conversation)
    if experiment_id is None:
        if getattr(conversation, "origin_type", None) == AGENT_LAB_ORIGIN_TYPE:
            raise ApiError(
                409,
                ErrorCode.AGENT_LAB_RECORD_INVALID,
                f"Conversation '{getattr(conversation, 'id', 'unknown')}' is not a valid Agent Lab record",
            )
        return
    parent = await ConversationService.get_conversation(experiment_id)
    if parent is None or not is_agent_lab_session_conversation(parent):
        raise ApiError(
            409, ErrorCode.AGENT_LAB_SESSION_NOT_FOUND, f"Agent Lab experiment '{experiment_id}' is no longer available"
        )
    await require_writable_agent_lab_session(parent)


async def dispatched_source_fingerprints(
    conversation: ConversationData, agent_ids: Iterable[str], *, session: AsyncSession | None = None
) -> dict[str, str]:
    """Each candidate agent's configuration fingerprint, under the session owner, for the lanes being dispatched."""
    owner_user_id = present(conversation.owner_user_id, "an Agent Lab session belongs to its creator")
    fingerprints = {}
    for agent_id in dict.fromkeys(agent_ids):
        try:
            fingerprints[agent_id] = await configuration_fingerprint(agent_id, owner_user_id, session=session)
        except EvaluationConfigurationConflict as exc:
            raise ApiError(409, ErrorCode.AGENT_LAB_DISPATCH_CONFLICT, str(exc)) from exc
    return fingerprints


async def require_source_unchanged(source: EvaluationLabSource, agent_id: str, user_id: str) -> None:
    """Refuse when the saved source agent changed since the session started, also inside a lane's proposed setup."""
    try:
        with proposed_setup_scope(None):
            await require_configuration_fingerprint(agent_id, user_id, source.source_config_fingerprint)
    except EvaluationConfigurationConflict as exc:
        raise ApiError(409, ErrorCode.AGENT_LAB_DISPATCH_CONFLICT, str(exc)) from exc
