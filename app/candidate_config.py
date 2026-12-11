"""Resolve candidate configuration overrides against their agent and convert them to dispatched request settings.

Agent Lab drafts and evaluation-run candidates share this one resolution and conversion path, so a configuration
is validated, evaluated, adopted and applied with the same meaning.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from app.api_errors import ApiError
from app.endpoints.shared import AgentRuntimeOverrides, BaseAgentRequest
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.database.connection import get_database
from framework.error_codes import ErrorCode
from framework.evals.run_requests import EvaluationCandidateCreateRequest, EvaluationRunCreateRequest
from framework.llm.llm_config import (
    LLM_CONFIG_KEYS,
    LLMGenerationConfig,
    build_llm_config,
    merge_inherited_llm_config,
)
from framework.llm.reasoning import ReasoningConfig, ReasoningNotSupportedError, configured_llm_reasoning
from framework.models.agent_models import AgentConfig
from framework.models.candidate_config_overrides import (
    CANDIDATE_PROMPT_LIST_FIELDS,
    CANDIDATE_RESOURCE_FIELDS,
    CandidateConfigOverrides,
    CandidateRuntimeOverrides,
)
from framework.services.agent_lab_resource_reads import get_agent_lab_available_resource_ids
from framework.services.agent_tool_assignment_service import get_active_agent_tool_assignments
from framework.services.evaluation_run_service import EvaluationModelConfig
from framework.services.prompt_config_service import get_prompt_config_service
from framework.services.runtime_resource_catalog import runtime_resource_catalog
from framework.services.tenant_llm_service import TenantModelPolicyError, resolve_tenant_model
from framework.services.tool_service import ToolService
from framework.utils.validation import validation_error_summary


@dataclass(frozen=True)
class CandidateResolutionContext:
    """The agent state a candidate may select from: assigned tools and entitled skills/artifacts."""

    source_agent: AgentConfig
    tool_ids: set[str]
    tool_names: dict[str, str]
    skill_ids: set[str]
    artifact_ids: set[str]


async def load_candidate_resolution_context(db: Any, agent_id: str) -> CandidateResolutionContext:
    source_agent = await db.get_agent(agent_id)
    if source_agent is None:
        raise ApiError(404, ErrorCode.AGENT_NOT_FOUND, "Source agent not found")
    assignments = await get_active_agent_tool_assignments(db, [agent_id])
    skill_ids, artifact_ids = await get_agent_lab_available_resource_ids(db, agent_id)
    tool_ids = set(assignments[agent_id].tool_ids) if agent_id in assignments else set()
    return CandidateResolutionContext(
        source_agent=source_agent,
        tool_ids=tool_ids,
        tool_names={tool.id: tool.name for tool in await ToolService.list_tools_by_ids(sorted(tool_ids))},
        skill_ids=skill_ids,
        artifact_ids=artifact_ids,
    )


def _require_saveable_prompt_blocks(config: CandidateConfigOverrides, location: tuple[int | str, ...]) -> None:
    """Reject added blocks placed in the user turn.

    Saving a candidate stores its added blocks as literal text, which an agent renders only in its system prompt.
    """
    for index, block in enumerate(config.prompt_blocks or []):
        if block.message != "system":
            path = ".".join(str(part) for part in (*location, "prompt_blocks", index, "message"))
            raise ApiError(
                422,
                ErrorCode.PROMPT_COMPOSITION_INVALID,
                f"{path}: added prompt block '{block.name}' must set message 'system'; a saved agent cannot render an "
                "added block in the user turn",
            )


async def resolve_candidate_overrides(
    config: CandidateConfigOverrides,
    *,
    db: Any,
    agent_id: str,
    tenant_id: str,
    principal: AuthenticatedPrincipal,
    runtime_defaults: dict[str, Any] | None = None,
    context: CandidateResolutionContext | None = None,
    allow_model_fallback: bool = False,
    location: tuple[int | str, ...] = (),
) -> CandidateConfigOverrides:
    """Validate one candidate configuration against the current agent and tenant policy.

    ``location`` is the configuration's path in the caller's request; settings errors name fields under it.
    """
    runtime_overrides = config.runtime_overrides
    _require_saveable_prompt_blocks(config, location)
    if context is None:
        context = await load_candidate_resolution_context(db, agent_id)

    def resolve_values(
        values: list[str] | None,
        label: str,
        allowed_ids: set[str],
    ) -> list[str] | None:
        if values is None:
            return None

        missing = [value for value in values if value not in allowed_ids]
        if missing:
            raise ApiError(
                422,
                ErrorCode.AGENT_LAB_RECOMMENDATION_RESOURCE_NOT_FOUND,
                f"Configuration references unknown {label}: {sorted(set(missing))}",
            )
        if len(values) != len(set(values)):
            raise ApiError(
                422,
                ErrorCode.AGENT_LAB_RECOMMENDATION_ASSIGNMENTS_DUPLICATED,
                f"Configuration contains duplicate {label} assignments",
            )
        return list(values)

    selected_tools = resolve_values(config.selected_tools, "tools", context.tool_ids)
    selected_skills = resolve_values(config.skills, "skills", context.skill_ids)
    selected_artifacts = resolve_values(config.artifacts, "artifacts", context.artifact_ids)

    # Derived playbooks/outputs and run scopes must compose under the same
    # dependency graph the run uses; an incomplete selection fails here.

    selected_tool_ids = context.tool_ids if selected_tools is None else set(selected_tools)
    try:
        await runtime_resource_catalog(
            db=db,
            agent_id=agent_id,
            skill_scope=selected_skills,
            artifact_scope=selected_artifacts,
            tool_names=frozenset(name for tool_id, name in context.tool_names.items() if tool_id in selected_tool_ids),
        )
    except ValueError as exc:
        raise ApiError(422, ErrorCode.AGENT_LAB_RECOMMENDATION_CONFIG_INVALID, str(exc)) from exc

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
            task="the candidate configuration",
            principal=principal,
            allow_fallback=allow_model_fallback,
            require_tools=require_tools,
            require_json_object=require_json_object,
            require_json_schema=require_json_schema,
        )
    except TenantModelPolicyError as exc:
        raise ApiError(422, ErrorCode.TENANT_MODEL_POLICY_VIOLATION, str(exc)) from exc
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
        raise ApiError(
            422,
            ErrorCode.AGENT_LAB_RUNTIME_SETTINGS_INVALID,
            "These settings cannot run: "
            + (
                validation_error_summary(exc, prefix=(*location, "runtime_overrides"))
                if isinstance(exc, ValidationError)
                else str(exc)
            ),
        ) from exc

    return config.model_copy(
        update={
            "runtime_overrides": CandidateRuntimeOverrides.model_validate(
                runtime_overrides.model_dump(exclude_none=True)
            ),
            "selected_tools": selected_tools,
            "skills": selected_skills,
            "artifacts": selected_artifacts,
        }
    )


def candidate_execution(
    runtime: AgentRuntimeOverrides,
    overrides: CandidateConfigOverrides,
    *,
    inherited_request_overrides: dict[str, Any],
) -> tuple[str, ReasoningConfig, dict[str, Any]]:
    """The model, reasoning and exact per-call request settings one resolved candidate dispatches with.

    ``inherited_request_overrides`` are settings the candidate builds on (a Lab draft's retained source
    attempt); added and removed prompt blocks extend the inherited lists, resource selections replace them.
    """
    values = runtime.model_dump(mode="json", exclude_none=True)
    reasoning = configured_llm_reasoning(values)
    if runtime.model is None or reasoning is None:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_MODEL_SETTINGS_REQUIRED,
            "The proposed model and reasoning settings must be explicit",
        )
    EvaluationCandidateCreateRequest(model_id=runtime.model, reasoning=reasoning)
    request_overrides = merge_inherited_llm_config(
        inherited_request_overrides,
        runtime.model_dump(mode="json", exclude_none=True, exclude={"reasoning"}),
    )
    request_overrides.pop("model")
    for field, value in overrides.resource_values().items():
        if value is not None:
            request_overrides[field] = (
                [*inherited_request_overrides.get(field, []), *value]
                if field in CANDIDATE_PROMPT_LIST_FIELDS
                else value
            )
    # Validate the exact dispatch shape before persisting a queued attempt.
    BaseAgentRequest.model_validate(
        {
            **request_overrides,
            "message": "validation",
            "message_id": "validation",
            "model": runtime.model,
            "reasoning": reasoning,
        }
    )
    return runtime.model, reasoning, request_overrides


def require_prompt_composition(config: CandidateConfigOverrides, prompt_config: Mapping[str, Any] | None) -> None:
    """Reject removals of blocks the agent does not compose and added blocks whose names are not new and distinct."""
    if not config.prompt_block_removals and not config.prompt_blocks:
        return
    if prompt_config is None:
        raise ApiError(422, ErrorCode.PROMPT_COMPOSITION_INVALID, "The agent's prompt composition is unavailable")
    missing_removals = sorted(set(config.prompt_block_removals or []) - set(prompt_config["block_ids"]))
    if missing_removals:
        raise ApiError(
            422,
            ErrorCode.PROMPT_COMPOSITION_INVALID,
            f"Cannot remove prompt blocks the agent does not compose: {missing_removals}",
        )
    composed = set(prompt_config["block_ids"]) - set(config.prompt_block_removals or [])
    added = [block.name for block in config.prompt_blocks or []]
    conflicting = sorted({name for name in added if name in composed or added.count(name) > 1})
    if conflicting:
        raise ApiError(
            422,
            ErrorCode.PROMPT_COMPOSITION_INVALID,
            f"Added prompt blocks must have new, distinct names: {conflicting}",
        )


async def resolve_run_candidates(
    request: EvaluationRunCreateRequest,
    configurations: list[EvaluationModelConfig],
    principal: AuthenticatedPrincipal,
) -> list[EvaluationModelConfig]:
    """Replace each overriding candidate's configuration with its resolved, exact dispatch settings.

    ``configurations`` are the request's candidates in order as run-again inheritance built them; a candidate
    without overrides keeps its configuration and runs its agent as configured.
    """
    if all(candidate.overrides is None for candidate in request.candidates):
        return configurations
    db = await get_database()
    context = await load_candidate_resolution_context(db, request.agent_id)
    prompt_config = (
        await (await get_prompt_config_service()).get_effective_prompt_config(
            agent_id=request.agent_id, user_id=principal.user_id
        )
        if any(
            candidate.overrides is not None
            and (candidate.overrides.prompt_blocks or candidate.overrides.prompt_block_removals)
            for candidate in request.candidates
        )
        else None
    )
    resolved_configurations = []
    for index, (candidate, configuration) in enumerate(zip(request.candidates, configurations, strict=True)):
        if candidate.overrides is None:
            resolved_configurations.append(configuration)
            continue
        candidate_path = ("candidates", index, "overrides")
        resolved = await resolve_candidate_overrides(
            CandidateConfigOverrides(
                **{field: getattr(candidate.overrides, field) for field in CANDIDATE_RESOURCE_FIELDS},
                runtime_overrides=CandidateRuntimeOverrides(
                    **candidate.overrides.runtime_overrides.model_dump(exclude_unset=True),
                    model=candidate.model_id,
                    reasoning=candidate.reasoning,
                ),
            ),
            db=db,
            agent_id=request.agent_id,
            tenant_id=principal.tenant_name,
            principal=principal,
            context=context,
            location=candidate_path,
        )
        require_prompt_composition(resolved, prompt_config)
        try:
            model, reasoning, request_overrides = candidate_execution(
                AgentRuntimeOverrides.model_validate(resolved.runtime_values()),
                resolved,
                inherited_request_overrides={},
            )
        except ValidationError as exc:
            raise ApiError(
                422,
                ErrorCode.EVAL_CANDIDATE_SETTINGS_INVALID,
                f"The candidate settings cannot run: {validation_error_summary(exc, prefix=candidate_path)}",
            ) from exc
        resolved_configurations.append(
            EvaluationModelConfig(
                model_id=model, reasoning=reasoning, request_overrides=request_overrides, label=candidate.label
            )
        )
    return resolved_configurations
