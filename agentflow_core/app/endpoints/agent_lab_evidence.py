"""Build evidence for Agent Lab recommendations from saved responses."""

from __future__ import annotations

import contextlib
from datetime import datetime
import json
from typing import Any

from agentflow_core.agent_lab.agent_lab_resource_reads import get_agent_lab_resource_options
from agentflow_core.app import agent_lab_sessions
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.app.conversations.conversation_trace_service import (
    RequestSnapshotWithheld,
    get_conversation_trace,
    get_public_request_snapshot,
)
from agentflow_core.app.endpoints.agent_lab_models import AgentLabSeedAudit
from agentflow_core.app.endpoints.agent_lab_session_state import _agent_lab_tool_definition
from agentflow_core.app.endpoints.meta import tenant_model_payloads
from agentflow_core.app.endpoints.principal_guards import is_tenant_admin_principal
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog.agent_tool_assignment_service import get_active_agent_tool_assignments
from agentflow_core.citations.egress import expand_visible_citation_parts
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import (
    AGENT_TEXT_PART_TYPE,
    ConversationData,
)
from agentflow_core.database.connection import get_database
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.model_registry import get_model_spec
from agentflow_core.llm.reasoning import supported_reasoning_efforts_payload
from agentflow_core.models.agent_lab_recommendations import (
    AgentLabEvidenceSnapshot,
    AgentLabFeedback,
)
from agentflow_core.prompts.catalog_projection import load_agent_prompt_block_catalog
from agentflow_core.prompts.prompt_config_service import get_prompt_config_service
from agentflow_core.tools.tool_service import ToolService
from agentflow_core.utils.invariants import present
from agentflow_core.workers.agent_lab_recommendations import (
    AgentLabEvidenceTooLarge,
    build_evidence_snapshot,
)


async def _source_response_request_snapshot(
    trace: dict[str, Any], conversation_id: str, call_id: str | None
) -> dict[str, Any] | None:
    successful = [
        call
        for call in trace.get("calls", [])
        if isinstance(call, dict)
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
    metadata = selected.get("request_snapshot_metadata") if selected is not None else None
    if call_id is None or not isinstance(metadata, dict):
        return None
    with contextlib.suppress(RequestSnapshotWithheld):
        return await get_public_request_snapshot(conversation_id, call_id, usage_event_key=metadata["usage_event_key"])


async def _build_agent_lab_recommendation_evidence(
    *,
    conversation: ConversationData,
    feedback: AgentLabFeedback,
    current_user: AuthenticatedPrincipal,
) -> AgentLabEvidenceSnapshot:
    payload = agent_lab_sessions.agent_lab_payload(conversation)
    raw_seed = payload.get("source_seed")
    if not isinstance(raw_seed, dict):
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_SEED_REQUIRED,
            "Automatic recommendations require a Lab session seeded from an original response",
        )
    seed = AgentLabSeedAudit.model_validate(raw_seed)
    source_conversation = await ConversationService.get_conversation(seed.source_conversation_id)
    if source_conversation is None:
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, "Source conversation not found")
    # A chat source requires read access to it; an evaluation source is authorized by its tenant evaluation run.
    if "evaluation_source" not in payload or not await is_tenant_admin_principal(
        current_user, detail="Tenant admin permission required"
    ):
        await require_conversation_access(source_conversation.id, current_user.user_id, required_access_level="viewer")
    if source_conversation.agent_id != seed.source_agent_id:
        raise ApiError(
            409, ErrorCode.CONVERSATION_AGENT_MISMATCH, "The source agent no longer matches the saved Lab seed"
        )
    source_agent_id = seed.source_agent_id
    db = await get_database()
    source_agent = await AgentDefinitionStore(db).get_agent(source_agent_id)
    if source_agent is None:
        raise ApiError(404, ErrorCode.AGENT_NOT_FOUND, "Source agent not found")

    source_assistant_part, source_trace, observed_request_snapshot, evidence_messages = await _load_evidence_messages(
        seed, source_conversation
    )

    tool_assignments = await get_active_agent_tool_assignments(db, [source_agent_id])
    source_tool_assignment = tool_assignments.get(source_agent_id)
    source_tool_ids = list(source_tool_assignment.tool_ids) if source_tool_assignment is not None else []
    tool_catalog = await ToolService.list_tools_by_ids(source_tool_ids)
    tool_catalog.sort(key=lambda tool: present(tool.created_at, "ToolData stamps created_at"), reverse=True)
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

    available_models, model_details = await _available_evidence_models(current_user)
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
        raise ApiError(422, ErrorCode.AGENT_LAB_EVIDENCE_TOO_LARGE, str(exc)) from exc


async def _load_evidence_messages(seed: AgentLabSeedAudit, source_conversation: ConversationData):
    source_user_part = await ConversationService.get_conversation_part(
        seed.source_user_part_id,
        conversation_id=source_conversation.id,
    )
    source_assistant_part = await ConversationService.get_conversation_part(
        seed.source_assistant_part_id,
        conversation_id=source_conversation.id,
    )
    if source_user_part is None or source_user_part.part_type != "user":
        raise ApiError(409, ErrorCode.AGENT_LAB_SOURCE_PROMPT_UNAVAILABLE, "The source user message is unavailable")
    if source_assistant_part is None or source_assistant_part.part_type != AGENT_TEXT_PART_TYPE:
        raise ApiError(
            409, ErrorCode.AGENT_LAB_SOURCE_RESPONSE_UNAVAILABLE, "The source assistant response is unavailable"
        )

    source_parts = await ConversationService.get_conversation_parts(
        source_conversation.id,
        limit=None,
        max_seq=source_assistant_part.seq,
    )
    focused_calls = sorted(
        {
            part.call_id
            for part in source_parts
            if source_user_part.seq <= part.seq <= source_assistant_part.seq
            and part.call_id
            and (
                not source_assistant_part.root_call_id
                or part.root_call_id == source_assistant_part.root_call_id
                or part.call_id == source_assistant_part.call_id
            )
        }
    )
    source_trace = await get_conversation_trace(
        source_conversation.id,
        call_ids=focused_calls,
        min_seq=source_user_part.seq - 1,
        max_seq=source_assistant_part.seq,
    )
    observed_request_snapshot = await _source_response_request_snapshot(
        source_trace, source_conversation.id, source_assistant_part.call_id
    )
    source_trace["execution_metrics"] = [
        metric.model_dump(mode="json")
        for metric in await ExecutionService.get_conversation_metrics(source_conversation.id, call_ids=focused_calls)
    ]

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
    return source_assistant_part, source_trace, observed_request_snapshot, evidence_messages


async def _available_evidence_models(current_user: AuthenticatedPrincipal):
    available_models = sorted(model["id"] for model in await tenant_model_payloads(current_user) if model["available"])
    if not available_models:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_RECOMMENDATION_MODELS_UNAVAILABLE,
            "No accessible models are available for recommendations. Check model access and retry.",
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
    return available_models, model_details
