"""Seeding an Agent Lab session from a chat: the observed turn, its prior history, settings and tool results."""

from __future__ import annotations

import asyncio
import hashlib
from typing import Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.app.endpoints.agent_lab_models import (
    AGENT_LAB_PROMPT_MAX_CHARS,
    AGENT_LAB_SESSION_MESSAGE_PART_LIMIT,
)
from agentflow_core.app.endpoints.attachment_access import gather_authorized_attachment_metadata_by_file_id
from agentflow_core.app.endpoints.attachments import AttachmentFileMetadataResponse, _attachment_file_metadata_response
from agentflow_core.app.endpoints.shared import AgentRuntimeOverrides
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.citations.egress import expand_visible_citation_parts
from agentflow_core.context.saved_agent_definition import SavedAgentDefinition
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.history_rebuilder import drop_superseded_compare_variants
from agentflow_core.database.admin_audit_store import record_audit_event
from agentflow_core.database.base import AGENT_TEXT_PART_TYPE, ConversationPartData
from agentflow_core.database.connection import get_database
from agentflow_core.database.session import DbSession
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.evaluation_lab import EvaluationLabSource
from agentflow_core.evals.tool_behavior import ToolBehavior
from agentflow_core.identity.authorization import principal_can_author_agent_resources
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.llm_parameter_receipts import get_final_request_receipt
from agentflow_core.model_requests.parameters import response_format_digest
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.models.recorded_tool_call import RecordedToolCall
from agentflow_core.security.redaction import redact_text, redact_value
from agentflow_core.stored_tool_results import complete_cached_result_value
from agentflow_core.utils.invariants import present
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.validation import require_exact_str

_OBSERVED_RESPONSE_MAX_CHARS = 100_000
_SEED_HISTORY_PART_LIMIT = AGENT_LAB_SESSION_MESSAGE_PART_LIMIT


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
        return require_exact_str(value, info.field_name, max_chars=128)


class AgentLabSeedTurn(BaseModel):
    """One visible turn of the source conversation before the seeded question."""

    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant"]
    content: str


class AgentLabSeed(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_conversation_id: str
    source_assistant_part_id: str
    source_user_part_id: str
    source_agent_id: str
    prompt: str
    response: str
    source_runtime_defaults: AgentRuntimeOverrides = Field(
        description="The settings that produced the observed response, read from its recorded request."
    )
    history: list[AgentLabSeedTurn] = Field(
        description="Visible turns before the seeded question; every candidate answers with this history."
    )
    recorded_tool_calls: list[RecordedToolCall] = Field(
        description="Tool calls of the observed turn with their results; seeded candidates receive these results."
    )
    attachments: list[AttachmentFileMetadataResponse] = Field(default_factory=list)


class LoadedAgentLabSeed(NamedTuple):
    seed: AgentLabSeed
    history_parts: list[ConversationPartData]
    source_owner_user_id: str | None


def agent_runtime_values(agent: AgentConfig) -> JsonObject:
    values = {
        field_name: agent.llm_config[field_name]
        for field_name in AgentRuntimeOverrides.model_fields
        if field_name in agent.llm_config
    }
    values["memory_policy"] = agent.memory_policy
    return values


_RECORDED_REQUEST_FIELDS = ("temperature", "max_tokens", "top_p", "frequency_penalty", "presence_penalty")


async def _recorded_source_runtime(
    agent: AgentConfig, conversation_id: str, call_id: str | None
) -> AgentRuntimeOverrides:
    """The runtime settings that produced a response, read from its final request's receipt.

    The receipt names the saved agent revision that ran; the agent's other settings are read from that revision,
    so a revision that has since changed cannot be described and is refused rather than substituted.
    """
    receipt = await get_final_request_receipt(conversation_id, call_id) if call_id is not None else None
    if receipt is None or receipt.parameters is None or receipt.saved_agent_definition is None:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_BASELINE_SNAPSHOT_INCOMPLETE,
            "The original response's agent version and request settings were not retained",
        )
    if receipt.saved_agent_definition != SavedAgentDefinition(
        agent_id=present(agent.id, "a stored agent has an id"), revision=agent.revision
    ):
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_SOURCE_AGENT_CHANGED,
            "The agent changed since this response; test a response from its current version",
        )
    parameters = receipt.parameters
    configured_model = agent.llm_config.get("model")
    if configured_model is not None and configured_model != parameters.model_id:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_BASELINE_MODEL_MISMATCH,
            "This response used a model chosen for that message, whose reasoning setting was not retained",
        )
    configured_format = agent.llm_config.get("response_format")
    if parameters.response_format_type is None:
        format_matches = configured_format is None
    else:
        sent_format = (
            configured_format
            if parameters.response_format_type == "json_schema"
            else {"type": parameters.response_format_type}
        )
        format_matches = (
            sent_format is not None and response_format_digest(sent_format) == parameters.response_format_sha256
        )
    if not format_matches:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_BASELINE_SNAPSHOT_INCOMPLETE,
            "The original response format differs from the agent's saved format",
        )
    values = agent_runtime_values(agent)
    values.update(
        {field_name: getattr(parameters, field_name) for field_name in _RECORDED_REQUEST_FIELDS},
        model=parameters.model_id,
    )
    if parameters.response_format_type is not None and parameters.response_format_type != "json_schema":
        values["response_format"] = {"type": parameters.response_format_type}
    try:
        return AgentRuntimeOverrides.model_validate({key: value for key, value in values.items() if value is not None})
    except ValidationError as exc:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_RUNTIME_SETTINGS_INVALID,
            f"The settings that produced this response no longer meet the Lab contract for agent '{agent.id}'",
        ) from exc


class _SourceTurnToolCallsUnavailable(ValueError):
    """The observed turn has a tool call whose complete result was not retained."""


async def _source_turn_recorded_tool_calls(
    conversation_id: str, user_part_id: str, assistant_part_id: str
) -> list[RecordedToolCall]:
    """Every tool call between the selected question and answer, in call order, with the result it returned."""
    user_part, answer_part = await asyncio.gather(
        ConversationService.get_conversation_part(user_part_id, conversation_id=conversation_id),
        ConversationService.get_conversation_part(assistant_part_id, conversation_id=conversation_id),
    )
    if user_part is None or answer_part is None:
        raise _SourceTurnToolCallsUnavailable("The observed turn is unavailable")
    parts = [
        part
        for part in await ConversationService.get_conversation_parts(
            conversation_id,
            min_seq=user_part.seq,
            max_seq=answer_part.seq,
            part_types=("tool_request", "tool_response"),
        )
        if answer_part.root_call_id is None or part.root_call_id == answer_part.root_call_id
    ]
    responses = {part.call_id: part for part in parts if part.part_type == "tool_response"}
    recorded: list[RecordedToolCall] = []
    for request in sorted((part for part in parts if part.part_type == "tool_request"), key=lambda part: part.seq):
        response = responses.get(request.call_id)
        if response is None or not isinstance(request.tool_name, str) or not isinstance(request.input_data, dict):
            raise _SourceTurnToolCallsUnavailable(f"The observed {request.tool_name!r} call has no recorded result")
        arguments = request.input_data
        if response.status == "failed":
            error = response.error_info if response.error_info is not None else response.output_data
            message = error.get("message") if isinstance(error, dict) else None
            recorded.append(
                RecordedToolCall(
                    tool_name=request.tool_name,
                    arguments=arguments,
                    status="failed",
                    error=redact_text(message if isinstance(message, str) and message else str(redact_value(error)))[
                        :2000
                    ],
                )
            )
            continue
        try:
            output, _, _ = complete_cached_result_value(response)
        except ValueError as exc:
            raise _SourceTurnToolCallsUnavailable(
                f"The observed {request.tool_name!r} call's complete result was not retained: {exc}"
            ) from exc
        recorded.append(
            RecordedToolCall(tool_name=request.tool_name, arguments=arguments, status="completed", output=output)
        )
    return recorded


async def _seed_history_parts(conversation_id: str, before_seq: int) -> list[ConversationPartData]:
    """The visible user and assistant turns that precede the seeded question, refused when beyond the Lab bound."""
    parts, _ = await ConversationService.list_conversation_message_parts(
        conversation_id, limit=_SEED_HISTORY_PART_LIMIT + 1
    )
    prior = [part for part in drop_superseded_compare_variants(parts) if part.seq < before_seq]
    if len(prior) > _SEED_HISTORY_PART_LIMIT:
        raise ApiError(
            422,
            ErrorCode.AGENT_LAB_SOURCE_REPLAY_TOO_LARGE,
            f"The source conversation has more than {_SEED_HISTORY_PART_LIMIT} earlier messages; "
            "test a response from a shorter conversation",
        )
    return [part for part in prior if isinstance(part.content, str) and part.content]


async def load_agent_lab_seed(
    request: AgentLabSeedRequest,
    current_user: AuthenticatedPrincipal,
    *,
    evaluation_source: EvaluationLabSource | None = None,
) -> LoadedAgentLabSeed:
    """Read a seed's observed turn, its prior history and the settings that produced it.

    A chat seed requires read access to its conversation. An evaluation seed is authorized by its evaluation run and
    takes its settings and tool responses from the evaluation.
    """
    if not principal_can_author_agent_resources(current_user):
        raise ApiError(
            403, ErrorCode.AGENT_LAB_SEED_FORBIDDEN, "A signed-in user is required to test responses in Agent Lab."
        )
    if evaluation_source is None:
        await require_conversation_access(
            request.source_conversation_id, current_user.user_id, required_access_level="viewer"
        )
    source_conversation = await ConversationService.get_conversation(request.source_conversation_id)
    if source_conversation is None:
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, "Source conversation not found")
    if source_conversation.agent_id != request.source_agent_id:
        raise ApiError(409, ErrorCode.CONVERSATION_AGENT_MISMATCH, "Source agent does not match the conversation")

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
        raise ApiError(422, ErrorCode.AGENT_LAB_SOURCE_RESPONSE_UNAVAILABLE, "Source response is unavailable")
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
        raise ApiError(422, ErrorCode.AGENT_LAB_SOURCE_PROMPT_UNAVAILABLE, "Source prompt is unavailable")
    if len(user_part.content) > AGENT_LAB_PROMPT_MAX_CHARS:
        raise ApiError(
            422,
            ErrorCode.AGENT_LAB_SOURCE_PROMPT_TOO_LARGE,
            f"Source prompt exceeds the {AGENT_LAB_PROMPT_MAX_CHARS}-character limit",
        )
    if len(assistant_part.content) > _OBSERVED_RESPONSE_MAX_CHARS:
        raise ApiError(
            422,
            ErrorCode.AGENT_LAB_SOURCE_RESPONSE_TOO_LARGE,
            f"Source response exceeds the {_OBSERVED_RESPONSE_MAX_CHARS}-character limit",
        )

    nearest_user_part = await ConversationService.get_latest_root_user_part_before_seq(
        source_conversation.id,
        assistant_part.seq,
    )
    if nearest_user_part is None or nearest_user_part.id != user_part.id:
        raise ApiError(422, ErrorCode.AGENT_LAB_SOURCE_PROMPT_MISMATCH, "Source prompt is not the response trigger")

    db = await get_database()
    source_agent = await AgentDefinitionStore(db).get_agent(request.source_agent_id)
    if source_agent is None:
        raise ApiError(409, ErrorCode.AGENT_UNAVAILABLE, "The selected response's source agent is unavailable")
    if evaluation_source is None:
        source_runtime_defaults = await _recorded_source_runtime(
            source_agent, source_conversation.id, assistant_part.call_id
        )
        try:
            recorded_tool_calls = await _source_turn_recorded_tool_calls(
                source_conversation.id, user_part.id, assistant_part.id
            )
        except _SourceTurnToolCallsUnavailable as exc:
            raise ApiError(409, ErrorCode.AGENT_LAB_SOURCE_TOOL_RESULTS_UNAVAILABLE, str(exc)) from exc
        try:
            ToolBehavior(mode="recorded", recorded_tool_calls=recorded_tool_calls)
        except ValidationError as exc:
            raise ApiError(
                422,
                ErrorCode.AGENT_LAB_SOURCE_REPLAY_TOO_LARGE,
                "The original response's tool results are too large to replay in Lab",
            ) from exc
    else:
        try:
            source_runtime_defaults = AgentRuntimeOverrides.model_validate(evaluation_source.runtime_overrides)
        except ValidationError as exc:
            raise ApiError(
                409,
                ErrorCode.AGENT_LAB_RUNTIME_SETTINGS_INVALID,
                f"Source agent '{request.source_agent_id}' has invalid runtime settings for Lab",
            ) from exc
        recorded_tool_calls = []

    history_parts = await expand_visible_citation_parts(
        await _seed_history_parts(source_conversation.id, user_part.seq), surface="agent_lab_seed"
    )
    [assistant_part] = await expand_visible_citation_parts([assistant_part], surface="agent_lab_seed")
    observed_response = present(assistant_part.content, "expansion keeps the checked text row's content")
    source_attachment_ids = (
        [item["file_id"] for item in user_part.enrichment_data.get("attachments", [])]
        if user_part.enrichment_data is not None
        else []
    )
    source_attachments = await gather_authorized_attachment_metadata_by_file_id(source_attachment_ids, current_user)
    seed = AgentLabSeed(
        source_conversation_id=source_conversation.id,
        source_assistant_part_id=assistant_part.id,
        source_user_part_id=user_part.id,
        source_agent_id=request.source_agent_id,
        prompt=user_part.content,
        response=observed_response,
        source_runtime_defaults=source_runtime_defaults,
        history=[
            AgentLabSeedTurn(
                role="user" if part.part_type == "user" else "assistant",
                content=present(part.content, "seed history keeps only turns with content"),
            )
            for part in history_parts
        ],
        recorded_tool_calls=recorded_tool_calls,
        attachments=[_attachment_file_metadata_response(item) for item in source_attachments.values()],
    )
    return LoadedAgentLabSeed(seed, history_parts, source_conversation.owner_user_id)


async def record_seed_read(
    current_user: AuthenticatedPrincipal, loaded: LoadedAgentLabSeed, lab_session_id: str, session: DbSession
) -> None:
    """Record, with the seeded session's write, that its creator read the source chat's turn."""
    seed = loaded.seed
    await record_audit_event(
        tenant_name=current_user.tenant_name,
        actor_user_id=current_user.user_id,
        actor_principal_kind=current_user.principal_kind,
        action="agent_lab.seed",
        resource_type="conversation",
        resource_id=seed.source_conversation_id,
        before=None,
        after={
            "lab_session_id": lab_session_id,
            "source_owner_user_id": loaded.source_owner_user_id,
            "source_user_part_id": seed.source_user_part_id,
            "source_assistant_part_id": seed.source_assistant_part_id,
            "source_prompt_sha256": hashlib.sha256(seed.prompt.encode()).hexdigest(),
            "source_response_sha256": hashlib.sha256(seed.response.encode()).hexdigest(),
            "history_turn_count": len(seed.history),
            "recorded_tool_call_count": len(seed.recorded_tool_calls),
        },
        session=session,
    )
