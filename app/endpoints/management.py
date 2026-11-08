# pyright: reportArgumentType=false
"""
Agent Management Endpoints.

This module contains endpoints for managing agents, tools, and sub-agents:
- GET agent info, config, and listings
- POST to register tools and sub-agents
- DELETE to remove tools and sub-agents
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
import copy
from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, model_validator
from sqlalchemy import or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.endpoints.catalog_exposure import (
    exposed_artifact_assignment_ids_by_agent,
    exposed_tool_assignment_ids,
)
from app.endpoints.knowledge_bases.helpers import (
    knowledge_base_assignment_authorizer,
    visible_knowledge_base_ids,
)
from app.endpoints.principal_guards import is_tenant_admin_principal, require_tenant_admin_principal
from app.endpoints.shared import (
    AGENT_MENTION_TYPE_KEYS_METADATA_KEY,
    AgentConfigResponse,
    AgentConfigUpdate,
    IntegrationDependencyRequest,
    MessageResponse,
    ResourceAvailabilityUpdate,
    ToolAgentInfo,
    ToolDryRunRequest,
    ToolGenerationRequest,
    ToolGenerationResponse,
    ToolInfo,
    ToolRegistrationRequest,
    ToolSummary,
    ToolUpdateRequest,
    _resolve_agent_db_id,
    _uses_toolkit_integration_dependencies,
    config_to_dict,
    get_agent_by_id,
    get_agent_registry,
    invalidate_runtime_caches_after_commit,
    logger,
    mention_type_keys_from_metadata,
)
from app.endpoints.tool_permissions import require_tool_scope_for_machine
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from config.settings import AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED
from framework.agent_request_options import validate_exact_non_empty_string
from framework.agents.display_name import resolve_agent_display_name, resolve_tool_display_name
from framework.agents.identity import is_main_agent
from framework.agents.registry_errors import DATABASE_UNAVAILABLE_ERRORS, AgentRegistryUnavailable
from framework.database._sqlstate import PG_UNIQUE_VIOLATION, sqlstate
from framework.database.connection import get_current_tenant, get_database
from framework.database.migration_models import Agent as AgentRow, AgentSubagents
from framework.exceptions import ToolError, ToolExecutionError, ToolValidationError
from framework.extensions.catalog_exposure import is_tool_exposed_in_catalog
from framework.integrations.availability import (
    agent_available_for_integrations,
    build_tool_integration_availability_snapshot,
    get_tool_integration_availability,
)
from framework.integrations.tool_dependencies import integration_dependency_payload
from framework.llm.model_registry import (
    ReasoningNotSupportedError,
    apply_llm_config_update,
    background_reasoning_for_model,
    require_tenant_owned_system_agent_llm_config_update,
)
from framework.mcp.service import McpService
from framework.mentions.catalog import list_mention_types
from framework.models.agent_models import AgentInfo
from framework.models.approval_models import (
    ApprovalConfig,
    ApprovalTimeoutSeconds,
    validate_approval_timeout_seconds,
)
from framework.models.enums import ExecutionType
from framework.models.prompt_chips import DEFAULT_PROMPT_CHIPS, effective_prompt_chips, prompt_chip_source
from framework.observability.usage_context import SYSTEM_USAGE_AGENT_NAME, LLMUsageContext
from framework.registry import tool_registry
from framework.security.redaction import redact_text, redact_value
from framework.services import ServiceRegistry
from framework.services.admin_audit_log_service import record_audit_event
from framework.services.agent_catalog_service import (
    AgentCatalogEntry,
    _require_agent_access,
    agent_catalog_entry,
    agent_metadata_lease,
    get_active_agent_catalog_entry,
    registry_error_contract,
)
from framework.services.agent_relationship_authority_service import (
    ActiveSubAgentRelationship,
    get_active_sub_agent_relationships,
)
from framework.services.agent_resource_tool_requirements import lock_catalog_resource_assignments
from framework.services.agent_tool_assignment_service import (
    ActiveAgentToolAssignments,
    get_active_agent_tool_assignments,
    require_active_agent_tool_assignments,
)
from framework.services.agent_tool_requirements import RequiredToolError, read_skill_dependency_graph
from framework.services.knowledge_base_assignments import (
    runtime_visible_knowledge_base_ids,
    validate_knowledge_base_ids,
)
from framework.services.resource_dependencies import ResourceGraph, required_resource_names, tool_companions
from framework.services.subagent_service import (
    InvalidToolAssignmentsError,
    validate_artifact_ids,
    validate_guardrail_ids,
    validate_skill_ids,
    validate_tool_approval_overrides,
    validate_tool_ids,
)
from framework.services.tenant_config_service import get_agent_display_name_override, get_agent_display_name_overrides
from framework.services.tool_service import (
    _UNSET,
    TOOL_INACTIVE_REASON_DELETED,
    TOOL_INACTIVE_REASON_GLOBAL_DISABLED,
    TOOL_INACTIVE_REASON_KEY,
    ToolCatalogRow,
    ToolData,
    ToolService,
    tool_runtime_from_data,
)
from framework.tools.assigned_catalog import resolve_assigned_tools
from framework.tools.catalog import (
    CUSTOM_TOOL_SOURCE,
    MCP_SERVER_TOOL_SOURCE,
    RUN_RESOURCE_TOOL_LABELS,
    SYSTEM_TOOL_SOURCE,
    is_default_for_new_agent,
    required_for_resource_labels,
    validate_tool_source,
)
from framework.tools.integration_dependencies import integration_dependencies_to_dicts
from framework.tools.tool import Tool
from framework.tools.tool_manager import ToolManager
from framework.utils.db_session import session_scope

# Router with authentication required for all routes
router = APIRouter(
    prefix="/agent",
    tags=["agent-management"],
    dependencies=[Depends(get_current_user)],
)


@dataclass(frozen=True)
class ToolAssignmentState:
    enabled: bool
    config: dict[str, Any]
    tool_enabled: bool = True
    assignment_enabled: bool = True
    tool_id: str | None = None
    persisted_tool: ToolData | None = None


class ToolApprovalUpdate(BaseModel):
    enabled: StrictBool
    timeout_seconds: ApprovalTimeoutSeconds | None = None


class ToolAssignmentConfigUpdate(BaseModel):
    """Per-agent tool assignment runtime config."""

    model_config = ConfigDict(extra="forbid")

    require_approval: StrictBool | None = None
    approval_timeout: ApprovalTimeoutSeconds | None = None
    execution_timeout: float | None = Field(default=None, ge=1, le=300)

    @model_validator(mode="after")
    def require_config_field(self) -> ToolAssignmentConfigUpdate:
        if not self.model_fields_set:
            raise ValueError("At least one tool assignment config field must be provided")
        return self


class ToolAvailabilityUpdate(ResourceAvailabilityUpdate):
    pass


async def _invalidate_runtime_caches(*agent_ids: str, tools: bool = False) -> None:
    await invalidate_runtime_caches_after_commit(
        *agent_ids,
        tools=tools,
        operation="agent management mutation",
        tool_state=tool_registry,
        registry_factory=get_agent_registry,
    )


def _validate_assignment_execution_timeout(value: Any, *, tool_name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        raise HTTPException(
            status_code=500,
            detail=f"agent_tools.config.execution_timeout for tool '{tool_name}' must be a positive number",
        )
    return float(value)


def _validate_assignment_approval_config(config: dict[str, Any], *, tool_name: str) -> ApprovalConfig | None:
    if "require_approval" not in config:
        return None
    require_approval = config["require_approval"]
    if not isinstance(require_approval, bool):
        raise HTTPException(
            status_code=500,
            detail=f"agent_tools.config.require_approval for tool '{tool_name}' must be a boolean",
        )
    if not require_approval:
        return None
    try:
        timeout = validate_approval_timeout_seconds(
            config.get("approval_timeout"),
            field_name=f"agent_tools.config.approval_timeout for tool '{tool_name}'",
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=500,
            detail=str(exc),
        ) from None
    return ApprovalConfig(enabled=True, timeout_seconds=timeout)


def _validated_parameter_type_hints(tool: Any) -> dict[str, str]:
    parameter_type_hints = getattr(tool, "parameter_type_hints", None)
    if parameter_type_hints is None:
        return {}
    if not isinstance(parameter_type_hints, dict) or any(
        not isinstance(key, str) or not isinstance(value, str) for key, value in parameter_type_hints.items()
    ):
        raise HTTPException(
            status_code=500,
            detail=f"tool.parameter_type_hints for tool '{tool.name}' must be a string map",
        )
    return dict(parameter_type_hints)


def _catalog_approval_config_from_persisted(
    persisted_tool: ToolData | ToolCatalogRow | None,
    *,
    tool_name: str,
) -> ApprovalConfig | None | Any:
    if persisted_tool is None:
        return _UNSET
    config = persisted_tool.configuration
    if not isinstance(config, dict):
        raise HTTPException(
            status_code=500,
            detail=f"tools.configuration for tool '{tool_name}' must be a JSON object",
        )
    if "require_approval" not in config:
        return _UNSET
    require_approval = config["require_approval"]
    if not isinstance(require_approval, bool):
        raise HTTPException(
            status_code=500,
            detail=f"tools.configuration.require_approval for tool '{tool_name}' must be a boolean",
        )
    if not require_approval:
        return None
    try:
        timeout = validate_approval_timeout_seconds(
            config.get("approval_timeout"),
            field_name=f"tools.configuration.approval_timeout for tool '{tool_name}'",
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=500,
            detail=str(exc),
        ) from None
    return ApprovalConfig(enabled=True, timeout_seconds=timeout)


def _apply_assignment_runtime_config(tool_manager: Any, tool_name: str, config: dict[str, Any]) -> None:
    if "require_approval" in config:
        tool_manager.set_approval_override(tool_name, _validate_assignment_approval_config(config, tool_name=tool_name))
    if "execution_timeout" in config:
        execution_timeout = _validate_assignment_execution_timeout(config["execution_timeout"], tool_name=tool_name)
        if execution_timeout is None:
            tool_manager.clear_execution_timeout_override(tool_name)
        else:
            tool_manager.set_execution_timeout_override(tool_name, execution_timeout)


def _tool_error_http_detail(error: ToolError) -> dict:
    """Canonical machine-parseable tool error envelope for API responses."""
    return {
        "error_type": error.error_type or error.__class__.__name__,
        "message": redact_text(error.message),
        "tool_name": error.tool_name,
        "retryable": error.is_retryable,
        "details": redact_value(error.details or {}),
        "inputs": redact_value(error.inputs or {}),
        "execution_id": error.execution_id,
    }


def _js_integration_dependencies_shape_error(deps: list[dict[str, Any]]) -> str:
    """Explain the toolkit integration_dependencies contract for JavaScript tools."""
    optional_note = (
        "integration_dependencies are optional; omit them or pass [] when the tool does not call "
        "external services (for example a pure date utility). "
    )
    first = deps[0] if deps and isinstance(deps[0], dict) else {}
    if "provider_id" in first:
        provider_id = first.get("provider_id")
        capability = first.get("capability")
        suggested_id = provider_id if isinstance(provider_id, str) and provider_id.strip() else "perplexity"
        received = f'{{"provider_id": {provider_id!r}, "capability": {capability!r}}}'
        expected = f'[{{"integration_id": "{suggested_id}", "mode": "required"}}]'
        return (
            optional_note
            + "When you do declare dependencies, JavaScript tools use a different shape than Python tools. "
            f"Received provider-style entry {received}; expected toolkit-style entries like {expected}. "
            "Valid mode values are required, optional, and runtime_only. "
            "You can also declare dependencies in JSDoc with "
            "@integrationDependencies.<integration_id> required."
        )
    return (
        optional_note + 'When provided, integration_dependencies entries must include "integration_id" and "mode", '
        'for example [{"integration_id": "perplexity", "mode": "required"}]. '
        "Valid mode values are required, optional, and runtime_only."
    )


def _integration_dependencies_payload(deps: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    if not deps:
        return []
    if not _uses_toolkit_integration_dependencies(deps):
        raise HTTPException(status_code=422, detail=_js_integration_dependencies_shape_error(deps))
    normalized: list[dict[str, str]] = []
    try:
        for entry in deps:
            validated = IntegrationDependencyRequest.model_validate(entry)
            normalized.append({"integration_id": validated.integration_id, "mode": validated.mode})
    except ValidationError as exc:
        detail = "; ".join(f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors())
        raise HTTPException(
            status_code=422,
            detail=f"Invalid integration_dependencies for JavaScript tools: {detail}",
        ) from exc
    return normalized


def _resolve_tool_registration_runtime(
    request: ToolRegistrationRequest,
) -> dict[str, Any]:
    from framework.tools.sandbox.deno_discover import DenoValidationUnavailable
    from framework.tools.sandbox.registration import (
        DenoToolRegistrationError,
        resolve_deno_tool_registration,
    )

    try:
        resolved = resolve_deno_tool_registration(
            name=request.name,
            description=request.description,
            function_code=request.function_code,
            sandbox_mode=request.sandbox_mode,
            export_name=request.export_name,
            param_names=request.param_names,
            args_schema=request.args_schema,
            param_descriptions=request.param_descriptions,
            integration_dependencies=_integration_dependencies_payload(request.integration_dependencies),
            network_allowlist=request.network_allowlist,
            supports_async=request.supports_async,
        )
    except DenoValidationUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except DenoToolRegistrationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "sandbox_mode": resolved.sandbox_mode,
        "export_name": resolved.export_name,
        "param_names": resolved.param_names,
        "args_schema": resolved.args_schema,
        "param_descriptions": resolved.param_descriptions,
        "integration_dependencies": resolved.integration_dependencies,
        "network_allowlist": resolved.network_allowlist,
        "supports_async": resolved.supports_async,
    }


def _resolve_tool_update_runtime(
    *,
    name: str,
    description: str,
    function_code: str,
    sandbox_mode: str,
    export_name: str | None,
    param_names: list[str] | None,
    args_schema: dict[str, Any] | None,
    param_descriptions: dict[str, str] | None,
    integration_dependencies: list[dict[str, Any]] | None,
    network_allowlist: list[str] | None,
    supports_async: bool,
) -> dict[str, Any]:
    request = ToolRegistrationRequest(
        name=name,
        description=description,
        function_code=function_code,
        sandbox_mode=sandbox_mode,  # type: ignore[arg-type]
        export_name=export_name,
        param_names=param_names,
        args_schema=args_schema,
        param_descriptions=param_descriptions,
        integration_dependencies=integration_dependencies,
        network_allowlist=network_allowlist or [],
        supports_async=supports_async,
    )
    return _resolve_tool_registration_runtime(request)


def _get_runtime_tool_by_id(agent, tool_id: str):
    """Look up an active runtime tool by runtime ID."""
    entry = agent.tool_manager.get_tool_by_id(tool_id)
    if entry is None or entry.role != ExecutionType.TOOL:
        return None
    return entry


def _build_agent_config_response(
    agent,
    kb_ids: list[str],
    skill_ids: list[str],
    artifact_ids: list[str],
    guardrail_ids: list[str],
    tool_assignments: ActiveAgentToolAssignments,
    *,
    sub_agent_count: int | None = None,
) -> AgentConfigResponse:
    """Build an AgentConfigResponse from an agent and its resource junctions."""
    config = agent.config
    icon_color = getattr(agent, "icon_color", None) or getattr(config, "icon_color", None)
    try:
        mention_type_keys = mention_type_keys_from_metadata(getattr(config, "metadata", None))
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    visible_tool_ids = exposed_tool_assignment_ids(tool_assignments)
    return AgentConfigResponse(
        name=agent.name,
        description=agent.description,
        icon=agent.icon,
        icon_color=icon_color,
        llm_config=config_to_dict(config.llm_config),
        memory_policy=config.memory_policy,
        retrieval_mode=config.retrieval_mode,
        additional_context=config.additional_context,
        max_turns=config.max_turns,
        voice=config.voice,
        style=config.style,
        verbosity=config.verbosity,
        prompt_chips=effective_prompt_chips(config.prompt_chips),
        prompt_chips_source=prompt_chip_source(config.prompt_chips),
        default_prompt_chips=list(DEFAULT_PROMPT_CHIPS),
        kb_retrieval_options=config.kb_retrieval_options,
        enable_reflection=config.enable_reflection,
        max_reflection_attempts=config.max_reflection_attempts,
        reflection_model=config.reflection_model,
        image_generation_model=config.image_generation_model,
        reflection_criteria=config.reflection_criteria,
        tenant_configurable_llm=config.tenant_configurable_llm,
        tool_ids=visible_tool_ids,
        kb_ids=kb_ids,
        skill_ids=skill_ids,
        artifact_ids=artifact_ids,
        guardrail_ids=guardrail_ids,
        mention_type_keys=mention_type_keys,
        tool_count=len(visible_tool_ids),
        sub_agent_count=len(agent.list_sub_agents()) if sub_agent_count is None else sub_agent_count,
    )


async def _load_agent_resource_assignments(
    db: Any,
    agent_id: str,
    *,
    session: AsyncSession | None = None,
) -> tuple[list[str], list[str], list[str], list[str], ActiveAgentToolAssignments]:
    async with session_scope(db, session) as scoped:
        kb_ids = (await db.get_knowledge_bases_by_agent_ids([agent_id], session=scoped))[agent_id]
        skill_ids = (await db.get_skills_by_agent_ids([agent_id], session=scoped))[agent_id]
        artifact_ids = (await db.get_artifacts_by_agent_ids([agent_id], session=scoped))[agent_id]
        guardrail_ids = (await db.get_guardrails_by_agent_ids([agent_id], session=scoped))[agent_id]
        tool_snapshots = await get_active_agent_tool_assignments(db, [agent_id], session=scoped)
        artifact_ids = (await exposed_artifact_assignment_ids_by_agent(db, {agent_id: artifact_ids}, session=scoped))[
            agent_id
        ]
    return (
        runtime_visible_knowledge_base_ids(kb_ids),
        skill_ids,
        artifact_ids,
        guardrail_ids,
        require_active_agent_tool_assignments(tool_snapshots, agent_id),
    )


class _MissingOverride:
    """Marker meaning "caller did not supply a tenant_override" so the
    single-agent path can do the DB lookup itself, while a batch caller can
    pass an explicit ``None`` (meaning "no override exists") to skip it."""


_OVERRIDE_UNSET = _MissingOverride()


async def _build_agent_info(
    agent,
    agent_id: str,
    tool_assignments: ActiveAgentToolAssignments,
    *,
    tenant_override: str | None | _MissingOverride = _OVERRIDE_UNSET,
    sub_agent_count: int | None = None,
) -> AgentInfo:
    """Build an AgentInfo response from an agent instance.

    ``tenant_override`` lets a batch caller (e.g. list-agents) read the
    full override map once and thread the resolved value (or explicit
    ``None``) per agent — avoiding N+1 DB hits. When omitted, single-agent
    callers (e.g. ``GET /agent/{id}``) get an automatic lookup so the
    response stays consistent with the list endpoint.
    """
    from framework.utils.icon_resolver import get_icon_metadata

    if isinstance(tenant_override, _MissingOverride):
        tenant_override = await get_agent_display_name_override(agent.name)

    icon_color = getattr(agent, "icon_color", None) or getattr(agent.config, "icon_color", None)
    icon_metadata = get_icon_metadata(
        icon=agent.icon,
        icon_type=agent.icon_type,
        icon_color=icon_color,
    )
    display_name = resolve_agent_display_name(
        name=agent.name,
        decorator_label=getattr(agent, "label", None),
        tenant_override=tenant_override,
    )
    return AgentInfo(
        id=agent_id,
        name=agent.name,
        display_name=display_name,
        retrieval_mode=agent.config.retrieval_mode,
        description=agent.description,
        icon=icon_metadata.get("icon"),
        icon_type=icon_metadata.get("type"),
        icon_url=icon_metadata.get("url"),
        icon_display=icon_metadata.get("display"),
        icon_color=icon_color,
        tool_count=tool_assignments.tool_count,
        sub_agent_count=len(agent.list_sub_agents()) if sub_agent_count is None else sub_agent_count,
        capabilities={
            "reflection": agent.config.enable_reflection,
        },
        prompt_chips=effective_prompt_chips(agent.config.prompt_chips),
        prompt_chips_source=prompt_chip_source(agent.config.prompt_chips),
        default_prompt_chips=list(DEFAULT_PROMPT_CHIPS),
    )


async def _mcp_server_name_map(*, session: AsyncSession | None = None) -> dict[str, str]:
    """Return ``{server_id: display_name}`` for all MCP servers in the tenant.

    Built once per list endpoint and threaded into ``_build_tool_info`` so MCP
    tools can name their source server without an N+1 lookup per tool.

    A failed statement is swallowed here but leaves a borrowed ``session``'s
    transaction aborted, so callers that pass one must make this their last
    read on it.
    """
    try:
        return await McpService.list_server_display_names(session=session)
    except Exception as exc:  # noqa: BLE001 - display enrichment must never break the tool catalog
        logger.warning(f"Could not resolve MCP server names for tool catalog: {exc}")
        return {}


def _mcp_server_id_for_tool(tool, persisted_tool: ToolData | ToolCatalogRow | None) -> str | None:
    """Extract the source MCP ``server_id`` for an MCP tool, else None.

    Prefers the runtime ``McpTool.mcp_config``; falls back to the persisted row's
    ``configuration.mcp.server_id`` when the runtime object is unavailable.
    """
    mcp_config = getattr(tool, "mcp_config", None)
    server_id = getattr(mcp_config, "server_id", None) if mcp_config is not None else None
    if server_id:
        return server_id
    if persisted_tool is not None and isinstance(persisted_tool.configuration, dict):
        mcp_cfg = persisted_tool.configuration.get("mcp")
        if isinstance(mcp_cfg, dict):
            return mcp_cfg.get("server_id")
    return None


def _tool_integration_dependencies_for_response(tool) -> list[dict[str, Any]]:
    """Return catalog-visible integration dependencies for one runtime tool."""
    declared = getattr(tool, "integration_dependencies", ()) or ()
    if declared:
        return integration_dependencies_to_dicts(declared)
    return integration_dependency_payload(tool.name)


async def _tool_integration_availability_for_response(tool) -> dict[str, Any] | None:
    """Return catalog-visible integration availability without blocking tool catalog reads on lookup failures."""
    dependency_payload = _tool_integration_dependencies_for_response(tool)
    if not dependency_payload:
        return None
    try:
        availability = await get_tool_integration_availability(tool, include_runtime_only=False)
    except Exception as exc:  # noqa: BLE001 - catalog metadata must remain visible if availability lookup fails.
        _log_tool_integration_availability_failure(tool, exc)
        return None
    if not availability.dependencies:
        return None
    return availability.to_dict()


async def _tool_integration_availability_map_for_response(
    tools: list[Any],
) -> dict[str, dict[str, Any] | None]:
    """Batch catalog-visible availability while preserving per-tool fail-open behavior."""
    tools_with_dependencies = [tool for tool in tools if _tool_integration_dependencies_for_response(tool)]
    if not tools_with_dependencies:
        return {}

    try:
        snapshot = await build_tool_integration_availability_snapshot(
            tools_with_dependencies,
            include_runtime_only=False,
        )
    except Exception as exc:  # noqa: BLE001 - catalog metadata must remain visible if snapshot setup fails.
        for tool in tools_with_dependencies:
            _log_tool_integration_availability_failure(tool, exc)
        return {tool.name: None for tool in tools_with_dependencies}

    availability_by_tool_name: dict[str, dict[str, Any] | None] = {}
    for tool in tools_with_dependencies:
        try:
            availability = snapshot.for_tool(tool.name)
        except Exception as exc:  # noqa: BLE001 - one provider failure must not hide catalog metadata.
            _log_tool_integration_availability_failure(tool, exc)
            availability_by_tool_name[tool.name] = None
            continue
        availability_by_tool_name[tool.name] = availability.to_dict() if availability.dependencies else None
    return availability_by_tool_name


def _log_tool_integration_availability_failure(tool, exc: Exception) -> None:
    reason = redact_text(str(exc), max_chars=500)
    logger.warning(
        f"Could not resolve integration availability for tool '{tool.name}': {reason}",
        event="tool_catalog.integration_availability_lookup_failed",
        data={"tool_name": getattr(tool, "name", None), "error_type": type(exc).__name__},
    )


async def _read_skill_dependency_graph() -> ResourceGraph:
    """The dependency graph with every active skill row's ``required_skills`` edges, for one single-tool response."""
    db = await get_database()
    async with db.async_session_factory() as session:
        return await read_skill_dependency_graph(session)


async def _build_tool_info(
    tool,
    agent,
    agent_id: str | None,
    enabled: bool = True,
    assignment_enabled: bool | None = None,
    runtime_available: bool = True,
    assignment_config: dict[str, Any] | None = None,
    persisted_tool: ToolData | None = None,
    mcp_server_names: dict[str, str] | None = None,
    assigned_agents: list[ToolAgentInfo] | None = None,
    integration_availability_by_tool_name: dict[str, dict[str, Any] | None] | None = None,
    tool_manager: ToolManager | None = None,
    *,
    resource_graph: ResourceGraph,
) -> ToolInfo:
    """Build a ToolInfo response, honoring per-agent approval overrides.

    ``mcp_server_names`` is an optional ``{server_id: display_name}`` map for batch
    server-name resolution on list endpoints. When omitted (single-tool endpoints),
    the name is resolved with one ``get_server`` lookup. List endpoints likewise
    pass ``integration_availability_by_tool_name`` to avoid per-tool provider reads.
    ``resource_graph`` is read once by the caller (on its read lease, or with
    ``_read_skill_dependency_graph`` for a single-tool write response).
    """
    tool_manager = tool_manager if tool_manager is not None else getattr(agent, "tool_manager", None)
    approval_getter = getattr(tool_manager, "get_effective_approval_config", None)
    effective = approval_getter(tool.name) if callable(approval_getter) else getattr(tool, "approval_config", None)
    timeout_getter = getattr(tool_manager, "get_effective_execution_timeout", None)
    if callable(timeout_getter):
        effective_execution_timeout = timeout_getter(tool.name)
    else:
        raw_execution_timeout = getattr(tool, "execution_timeout", None)
        effective_execution_timeout = float(raw_execution_timeout) if raw_execution_timeout is not None else None
    get_examples = getattr(tool, "get_examples", None)
    examples = get_examples() if callable(get_examples) else []
    if not isinstance(examples, list):
        examples = []
    version = int(getattr(tool, "version", getattr(tool, "revision", 1)) or 1)
    updated_at = getattr(tool, "updated_at", None)
    catalog_approval = _catalog_approval_config_from_persisted(persisted_tool, tool_name=tool.name)
    if assignment_config is not None and "require_approval" in assignment_config:
        require_approval = assignment_config["require_approval"]
        if not isinstance(require_approval, bool):
            raise HTTPException(
                status_code=500,
                detail=f"agent_tools.config.require_approval for tool '{tool.name}' must be a boolean",
            )
        requires_approval = require_approval
    elif catalog_approval is not _UNSET:
        requires_approval = catalog_approval.enabled if isinstance(catalog_approval, ApprovalConfig) else False
    else:
        requires_approval = effective.enabled if isinstance(effective, ApprovalConfig) else False
    execution_timeout_overridden = False
    if assignment_config is not None and "execution_timeout" in assignment_config:
        config_timeout = _validate_assignment_execution_timeout(
            assignment_config["execution_timeout"],
            tool_name=tool.name,
        )
        if config_timeout is not None:
            effective_execution_timeout = config_timeout
            execution_timeout_overridden = True
    elif tool_manager is not None:
        override_getter = getattr(tool_manager, "has_execution_timeout_override", None)
        execution_timeout_overridden = bool(callable(override_getter) and override_getter(tool.name))
    updated_at_iso = updated_at.isoformat() if isinstance(updated_at, datetime) else updated_at
    # ``input_schema_openai`` returns the cached ``_openai_parameters_schema``
    # nested in ``_tool_definition`` (shared via ``ToolManager._tools_cache``).
    # Deepcopy at the API boundary so a downstream mutation of ``parameters``
    # cannot corrupt the tool's cached schema.
    raw_parameters = getattr(tool, "input_schema_openai", None) or {}
    parameter_type_hints = _validated_parameter_type_hints(tool)
    display_name = resolve_tool_display_name(
        name=tool.name,
        decorator_label=getattr(tool, "label", None),
    )
    if persisted_tool is not None:
        source = persisted_tool.source
    else:
        source = validate_tool_source(getattr(tool, "source", SYSTEM_TOOL_SOURCE))
    tool_info_id = persisted_tool.id if persisted_tool is not None else tool.id
    mcp_server_id = _mcp_server_id_for_tool(tool, persisted_tool) if source == MCP_SERVER_TOOL_SOURCE else None
    mcp_server_name: str | None = None
    if mcp_server_id:
        if mcp_server_names is not None:
            mcp_server_name = mcp_server_names.get(mcp_server_id)
        else:
            server = await McpService.get_server(mcp_server_id)
            mcp_server_name = server.display_name if server is not None else None
    return ToolInfo(
        id=tool_info_id,
        name=tool.name,
        display_name=display_name,
        description=getattr(tool, "description", None) or "",
        parameters=copy.deepcopy(raw_parameters),
        parameter_type_hints=parameter_type_hints,
        group=getattr(tool, "group", None),
        tags=getattr(tool, "tags", None) or [],
        icon=getattr(tool, "icon", None),
        icon_variant=getattr(tool, "icon_variant", None),
        icon_color=getattr(tool, "icon_color", None),
        animation_type=getattr(tool, "animation_type", None),
        timeline_source=getattr(tool, "timeline_source", None),
        show_in_timeline=getattr(tool, "show_in_timeline", True),
        show_in_panel=getattr(tool, "show_in_panel", False),
        runtime_visibility=getattr(tool, "runtime_visibility", "always"),
        examples=examples,
        requires_approval=requires_approval,
        execution_timeout=effective_execution_timeout,
        execution_timeout_overridden=execution_timeout_overridden,
        enabled=enabled,
        assignment_enabled=assignment_enabled,
        runtime_available=runtime_available,
        auth=getattr(tool, "auth", None),
        supports_async=getattr(tool, "supports_async", False),
        client_dependencies=list(getattr(tool, "client_dependencies", ()) or []),
        integration_dependencies=_tool_integration_dependencies_for_response(tool),
        integration_availability=(
            await _tool_integration_availability_for_response(tool)
            if integration_availability_by_tool_name is None
            else integration_availability_by_tool_name.get(tool.name)
        ),
        has_credentials=getattr(tool, "credentials", None) is not None,
        source=source,
        created_by_user_id=persisted_tool.created_by_user_id if persisted_tool is not None else None,
        default_for_new_agent=is_default_for_new_agent(tool.name),
        required_for=list(required_for_resource_labels(tool.name)),
        required_tools=list(tool_companions().get(tool.name, ())),
        required_skills=required_resource_names("tool", tool.name, "skill", graph=resource_graph),
        required_artifacts=required_resource_names("tool", tool.name, "artifact", graph=resource_graph),
        available_during=list(RUN_RESOURCE_TOOL_LABELS.get(tool.name, ())),
        required_by=assignment_config.get("_required_by", []) if assignment_config is not None else [],
        automatically_attached=bool(assignment_config and assignment_config.get("_managed_by_tool_requirement")),
        # The per-agent fallback mirrors the global catalog's ``agents``
        # contract: only an enabled assignment counts as an active one.
        agents=assigned_agents
        if assigned_agents is not None
        else (
            [ToolAgentInfo(id=agent_id, name=agent.name)]
            if enabled and agent_id is not None and agent is not None
            else []
        ),
        mcp_server_id=mcp_server_id,
        mcp_server_name=mcp_server_name,
        revision=version,
        version=version,
        updated_at=updated_at_iso,
    )


def _require_can_mutate_persisted_tool(tool_data) -> None:
    """Reject edits to system tools.

    Tenant-admin gating happens upstream in every caller, and any tenant admin
    may manage user tools — including tools created by departed users.
    """
    if tool_data.source == SYSTEM_TOOL_SOURCE:
        raise HTTPException(status_code=403, detail="System tools cannot be modified through this endpoint")
    if (getattr(tool_data, "metadata", None) or {}).get("created_via") == "custom_api_integration":
        raise HTTPException(
            status_code=403,
            detail="Custom API operation tools are managed through the integrations endpoint",
        )


async def _delete_persisted_user_tool_if_unassigned(persisted: ToolData) -> None:
    """Soft-delete a persisted user tool when it has no active agent assignments."""
    if (persisted.metadata or {}).get(TOOL_INACTIVE_REASON_KEY) == TOOL_INACTIVE_REASON_DELETED:
        return

    _require_can_mutate_persisted_tool(persisted)

    active_assignments = await ToolService.count_active_assignments(persisted.id)
    if active_assignments > 0:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Tool '{persisted.name}' is still assigned to {active_assignments} agent(s). "
                "Unassign it from every agent before deleting."
            ),
        )

    try:
        deleted = await ToolService.delete_tool(persisted.id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    if not deleted:
        raise HTTPException(
            status_code=409,
            detail=(f"Tool '{persisted.name}' could not be deleted because it still has active agent assignments"),
        )


async def _resolve_persisted_user_tool_for_delete(tool_identifier: str) -> ToolData:
    persisted = await ToolService.get_tool(tool_identifier)
    if persisted is None:
        persisted = await ToolService.get_tool_by_name(tool_identifier, include_inactive=True)
    if persisted is None:
        raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
    if (persisted.metadata or {}).get(TOOL_INACTIVE_REASON_KEY) == TOOL_INACTIVE_REASON_DELETED:
        raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
    return persisted


async def _require_custom_tool_delete_permission(current_user: AuthenticatedPrincipal, tool: ToolData) -> None:
    """Allow a custom tool's creator or a tenant admin to delete it.

    Only ``custom`` tools are user-owned resources. System, MCP-server, and
    toolkit tools are managed by their own lifecycle owners (code registry,
    connected MCP servers, toolkit integrations) and are never deletable here.
    """
    if tool.source != CUSTOM_TOOL_SOURCE:
        raise HTTPException(status_code=403, detail="Only custom tools can be deleted")
    if tool.created_by_user_id is not None and tool.created_by_user_id == current_user.user_id:
        return
    if await is_tenant_admin_principal(
        current_user,
        detail="Only a custom tool's creator or a tenant admin may delete it.",
    ):
        return
    raise HTTPException(
        status_code=403,
        detail="Only a custom tool's creator or a tenant admin may delete it.",
    )


async def _require_agent_control_plane_admin(current_user: AuthenticatedPrincipal) -> None:
    if getattr(current_user, "token_use", None) == "runtime_session":
        raise HTTPException(status_code=403, detail="Tenant admin permission required for agent control-plane changes.")
    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required for agent control-plane changes."
    )


async def _resolve_persisted_agent_db_id(agent_ref: str) -> str:
    """Resolve an agent path reference (DB id or name) to its persisted DB id."""
    if not isinstance(agent_ref, str) or not agent_ref or agent_ref != agent_ref.strip():
        raise HTTPException(status_code=400, detail="Agent ID is required")

    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            text(
                """
                SELECT id
                FROM agents
                WHERE id = :agent_ref OR lower(name) = lower(:agent_ref)
                LIMIT 1
                """
            ),
            {"agent_ref": agent_ref},
        )
        row = result.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"Agent with ID '{agent_ref}' not found")
        return str(row.id)


def _tool_data_from_assignment_row(row) -> ToolData:
    catalog_config = {} if row.configuration is None else row.configuration
    if not isinstance(catalog_config, dict):
        # Only an enabled assignment of an active tool is materialized. Disabled
        # and inactive rows are status-only, so legacy data there stays readable.
        if row.is_active and row.tool_is_active:
            raise HTTPException(
                500, detail=f"tools.configuration for tool '{row.persisted_tool_name}' must be a JSON object"
            )
        catalog_config = {}
    return ToolData(
        id=str(row.tool_id),
        name=str(row.persisted_tool_name),
        description=row.description,
        function_code=row.function_code,
        configuration=catalog_config,
        created_by_user_id=str(row.created_by_user_id) if row.created_by_user_id else None,
        source=validate_tool_source(row.source),
        created_at=row.created_at,
        updated_at=row.updated_at,
        is_active=bool(row.tool_is_active),
        metadata=row.metadata or {},
    )


async def _materialize_tool_catalog(
    agent: AgentCatalogEntry, assignments: dict[str, ToolAssignmentState]
) -> ToolManager:
    agent_id = agent.config.id
    assert agent_id is not None
    active = {name: state for name, state in assignments.items() if state.enabled}
    persisted = {name: state.persisted_tool for name, state in active.items() if state.persisted_tool is not None}
    # The registry build this replaces reported an unbuildable tool as a retryable 503.
    with registry_error_contract(agent_id):
        _all_tools, available = await resolve_assigned_tools(agent.name, sorted(active), persisted_tools=persisted)
        manager = ToolManager(agent.name)
        for tool in available:
            manager.register_tool(tool)
        manager.apply_catalog_policies(
            agent.config.id,
            [
                SimpleNamespace(name=name, configuration=state.persisted_tool.configuration)
                for name, state in active.items()
                if state.persisted_tool is not None
            ],
        )
        manager.apply_assignment_policies(agent_id, {name: state.config for name, state in active.items()})
    return manager


@dataclass(frozen=True, slots=True)
class ToolCatalogRead:
    """One read lease's view of an agent's tool catalog."""

    entries: dict[str, AgentCatalogEntry]
    assignments: dict[str, dict[str, ToolAssignmentState]]
    persisted: ToolData | None
    # Read only for callers that build tool responses (``include_resource_graph=True``).
    resource_graph: ResourceGraph | None

    def require_resource_graph(self) -> ResourceGraph:
        if self.resource_graph is None:
            raise RuntimeError("Tool catalog was read without its resource graph")
        return self.resource_graph


async def _read_tool_catalogs(
    agent_id: str,
    *,
    include_resource_graph: bool,
    child_id: str | None = None,
    tool_identifier: str | None = None,
    include_parent_tools: bool = False,
) -> ToolCatalogRead:
    """Read the agent catalog entries, their tool assignments, an optional persisted tool and, when tool
    responses are built from it, the skill dependency graph, all on one read lease."""
    db = await get_database()
    async with agent_metadata_lease(db, agent_id) as session:
        parent = await get_active_agent_catalog_entry(agent_id, session=session)
        entries = {agent_id: parent}
        child: AgentCatalogEntry | None = None
        if child_id is not None:
            try:
                validate_exact_non_empty_string(child_id, "subagent_id", required=True)
            except ValueError:
                raise HTTPException(400, detail="Sub-agent ID is required") from None
            row = await session.scalar(
                select(AgentRow)
                .join(AgentSubagents, AgentSubagents.child_id == AgentRow.id)
                .where(
                    AgentSubagents.parent_id == parent.config.id,
                    or_(AgentRow.id == child_id, AgentRow.name == child_id),
                    AgentSubagents.is_active.is_(True),
                    AgentRow.is_active.is_(True),
                )
                .order_by((AgentRow.id == child_id).desc(), AgentRow.id)
                .limit(1)
            )
            if row is None:
                raise HTTPException(404, detail=f"Sub-agent '{child_id}' not found")
            child = _require_agent_access(agent_catalog_entry(db._agent_to_data(row)))
            assert child.config.id is not None
            entries[child.config.id] = child
        assignment_ids = list(entries)
        if (
            child is not None
            and not include_parent_tools
            and not getattr(child.implementation, "_inherit_parent_tools", False)
        ):
            assert child.config.id is not None
            assignment_ids = [child.config.id]
        assignments = await _get_agent_tool_assignments_by_agent_ids(assignment_ids, session=session)
        persisted = (
            await ToolService.get_tool(tool_identifier, session=session) if tool_identifier is not None else None
        )
        resource_graph = await read_skill_dependency_graph(session) if include_resource_graph else None
    if (
        child is not None
        and AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED
        and not await agent_available_for_integrations(
            child.name, parent_agent_name=parent.name, tenant_id=get_current_tenant()
        )
    ):
        raise HTTPException(404, detail=f"Sub-agent '{child_id}' not found")
    return ToolCatalogRead(entries=entries, assignments=assignments, persisted=persisted, resource_graph=resource_graph)


async def _get_agent_tool_assignments(
    agent_id: str, *, session: AsyncSession | None = None
) -> dict[str, ToolAssignmentState]:
    return (await _get_agent_tool_assignments_by_agent_ids([agent_id], session=session))[agent_id]


async def _get_agent_tool_assignments_by_agent_ids(
    agent_ids: list[str], *, session: AsyncSession | None = None
) -> dict[str, dict[str, ToolAssignmentState]]:
    """Read direct assignments for the requested catalog targets in one query."""
    db = await get_database()
    async with session_scope(db, session) as scoped:
        rows = await scoped.execute(
            text("""
                SELECT
                    at.agent_id,
                    at.is_active,
                    at.config,
                    t.id AS tool_id,
                    t.name AS persisted_tool_name,
                    t.description,
                    t.function_code,
                    t.configuration,
                    t.created_by_user_id,
                    t.is_active AS tool_is_active,
                    t.source,
                    t.created_at,
                    t.updated_at,
                    t.extra_metadata AS metadata
                FROM agent_tools at
                JOIN tools t ON t.id = at.tool_id
                WHERE at.agent_id = ANY(CAST(:agent_ids AS text[]))
            """),
            {"agent_ids": agent_ids},
        )
        assignments: dict[str, dict[str, ToolAssignmentState]] = {agent_id: {} for agent_id in agent_ids}
        for row in rows.fetchall():
            tool_name = str(row.persisted_tool_name)
            if not isinstance(row.config, dict):
                raise HTTPException(
                    status_code=500,
                    detail=f"agent_tools.config for tool '{tool_name}' must be a JSON object",
                )
            persisted_tool = _tool_data_from_assignment_row(row)
            if (persisted_tool.metadata or {}).get(TOOL_INACTIVE_REASON_KEY) == TOOL_INACTIVE_REASON_DELETED:
                continue
            assignments[row.agent_id][tool_name] = ToolAssignmentState(
                enabled=bool(row.is_active and row.tool_is_active),
                config=row.config,
                tool_enabled=bool(row.tool_is_active),
                assignment_enabled=bool(row.is_active),
                tool_id=persisted_tool.id,
                persisted_tool=persisted_tool,
            )
        return assignments


def _runtime_tools_for_unloaded_assignments(
    unloaded_assignments: dict[str, ToolAssignmentState],
) -> list[Any]:
    """Resolve persisted assignments absent from the runtime tool manager."""
    if not unloaded_assignments:
        return []

    resolved: dict[str, Any] = {}
    for tool_name, assignment in sorted(unloaded_assignments.items()):
        persisted = assignment.persisted_tool
        if persisted is not None and not persisted.runtime_available:
            continue
        tool = tool_registry.get_tool(tool_name)
        if tool is not None:
            resolved[tool_name] = tool
            continue
        if persisted is not None:
            try:
                runtime_tool = _runtime_tool_from_catalog_row(persisted)
                if runtime_tool is not None:
                    resolved[persisted.name] = runtime_tool
            except ValueError as exc:
                logger.warning(
                    f"Skipping unloaded tool '{persisted.name}' with invalid persisted runtime config: {exc}"
                )

    return [resolved[name] for name in sorted(resolved)]


def _runtime_tool_from_catalog_row(persisted_tool):
    """Resolve a persisted global catalog row to a live runtime tool."""
    if not persisted_tool.runtime_available:
        return None
    runtime_tool = tool_registry.get_tool(persisted_tool.name)
    if runtime_tool is not None:
        return runtime_tool

    if persisted_tool.source == SYSTEM_TOOL_SOURCE:
        return None

    return tool_runtime_from_data(persisted_tool)


def _belongs_in_global_tool_catalog(persisted_tool) -> bool:
    """Return whether a tools row is part of reversible global settings."""
    if persisted_tool.is_active or persisted_tool.source == SYSTEM_TOOL_SOURCE:
        return True
    return (persisted_tool.metadata or {}).get(TOOL_INACTIVE_REASON_KEY) == TOOL_INACTIVE_REASON_GLOBAL_DISABLED


async def _ensure_tool_catalog_for_settings() -> None:
    """Converge the tenant catalog once, then reuse the loaded tenant state."""
    db = await get_database()
    await tool_registry.ensure_system_tools_synced_to_db(db, raise_on_error=False)


async def _active_agents_by_tool_id(
    tool_id: str | None = None, *, tool_ids: list[str] | None = None, session: AsyncSession | None = None
) -> dict[str, list[ToolAgentInfo]]:
    """Return active direct assignments for catalog display.

    ``tool_id`` narrows the query to one catalog tool for single-tool
    mutation responses; the list endpoint omits it to fetch the whole map.
    """
    db = await get_database()
    async with session_scope(db, session) as scoped_session:
        result = await scoped_session.execute(
            text("""
                SELECT at.tool_id::text AS tool_id, a.id::text AS agent_id, a.name AS agent_name
                FROM agent_tools at
                JOIN agents a ON a.id = at.agent_id
                JOIN tools t ON t.id = at.tool_id
                WHERE at.is_active = true AND a.is_active = true AND t.is_active = true
                  AND (CAST(:tool_id AS text) IS NULL OR at.tool_id = CAST(:tool_id AS uuid))
                  AND (CAST(:tool_ids AS text[]) IS NULL
                       OR at.tool_id = ANY(CAST(CAST(:tool_ids AS text[]) AS uuid[])))
                ORDER BY lower(a.name), a.id
            """),
            {"tool_id": tool_id, "tool_ids": tool_ids},
        )
    agents_by_tool_id: dict[str, list[ToolAgentInfo]] = {}
    for row in result.fetchall():
        agents_by_tool_id.setdefault(row.tool_id, []).append(ToolAgentInfo(id=row.agent_id, name=row.agent_name))
    return agents_by_tool_id


async def _resolve_global_tool_for_enablement(tool_identifier: str):
    persisted = await ToolService.get_tool(tool_identifier)
    if persisted is None:
        raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
    _require_catalog_exposed_tool(persisted.name, tool_identifier)
    if not _belongs_in_global_tool_catalog(persisted):
        raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found in the global tool catalog")

    try:
        runtime_tool = _runtime_tool_from_catalog_row(persisted)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Tool '{tool_identifier}' cannot be loaded: {exc}") from exc

    if runtime_tool is None:
        raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' is not available in the runtime catalog")
    return persisted, runtime_tool


async def _resolve_tool_for_enablement(agent, tool_identifier: str) -> tuple[Any | None, ToolData | None]:
    """Resolve active or inactive tools by ID only."""
    persisted = await ToolService.get_tool(tool_identifier)
    if persisted is None:
        return _get_runtime_tool_by_id(agent, tool_identifier), None

    tool = agent.tool_manager.get_tool(persisted.name)
    if tool is not None and tool.role == ExecutionType.TOOL:
        return tool, persisted
    try:
        return _runtime_tool_from_catalog_row(persisted), persisted
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Tool '{tool_identifier}' cannot be loaded: {exc}") from exc


def _require_tool_assignment_scope(
    *,
    agent,
    agent_id: str,
    tool_name: str,
    assignments: dict[str, ToolAssignmentState],
    allow_active_catalog_tool: bool = False,
) -> None:
    """Require PATCH enablement to target an assignment or active catalog tool."""
    if tool_name in assignments:
        return
    if agent.tool_manager.get_tool(tool_name):
        return
    if allow_active_catalog_tool:
        return
    raise HTTPException(status_code=404, detail=f"Tool assignment '{tool_name}' not found for agent '{agent_id}'")


def _require_tool_entry(tool, tool_identifier: str) -> None:
    if getattr(tool, "role", None) != ExecutionType.TOOL:
        raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")


def _require_catalog_exposed_tool(tool_name: str, tool_identifier: str) -> None:
    if not is_tool_exposed_in_catalog(tool_name):
        raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")


async def _validate_agent_mention_type_keys(db: Any, mention_type_keys: list[str]) -> None:
    known_mention_type_keys = {definition.key for definition in await list_mention_types(db)}
    unknown_mention_type_keys = [key for key in mention_type_keys if key not in known_mention_type_keys]
    if unknown_mention_type_keys:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown mention type keys: {', '.join(unknown_mention_type_keys)}",
        )


async def _apply_agent_config_updates(
    agent_id: str,
    config_update: AgentConfigUpdate,
    *,
    authorize_kb_assignment=None,
) -> AgentConfigResponse:
    """Apply config updates to an agent and return the updated response."""
    db = await get_database()
    existing_agent = await db.get_agent(agent_id)
    if existing_agent is None:
        raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

    if existing_agent.is_system_agent:
        if not is_main_agent(existing_agent):
            allowed_system_fields = {
                "kb_retrieval_options",
                "memory_policy",
                "retrieval_mode",
                "enable_reflection",
                "max_reflection_attempts",
                "reflection_model",
                "image_generation_model",
                "reflection_criteria",
                "llm_config",
            }
            if config_update.model_fields_set - allowed_system_fields:
                raise HTTPException(status_code=403, detail="Cannot edit system agent configuration")
        if config_update.llm_config is not None and (
            is_main_agent(existing_agent) or not existing_agent.tenant_configurable_llm
        ):
            try:
                require_tenant_owned_system_agent_llm_config_update(
                    existing_agent.llm_config,
                    config_update.llm_config,
                )
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc

    mention_type_keys_was_set = "mention_type_keys" in config_update.model_fields_set
    prompt_chips_was_set = "prompt_chips" in config_update.model_fields_set
    new_mention_type_keys = config_update.mention_type_keys if mention_type_keys_was_set else None
    updates = config_update.model_dump(exclude_none=True)
    if prompt_chips_was_set and config_update.prompt_chips is None:
        updates["prompt_chips"] = None
    # Explicit null on model overrides restores inheritance; preserve it through exclude_none.
    if "image_generation_model" in config_update.model_fields_set:
        updates["image_generation_model"] = config_update.image_generation_model
    if "reflection_model" in config_update.model_fields_set and config_update.reflection_model is None:
        updates["reflection_model"] = None
    # Explicit null or empty string on reflection_criteria means "clear the rubric
    # addendum" — store NULL so the cleared state is consistent, and carry it
    # through the exclude_none dump.
    if "reflection_criteria" in config_update.model_fields_set and not config_update.reflection_criteria:
        updates["reflection_criteria"] = None
    resource_fields = config_update.model_fields_set & {
        "tool_ids",
        "kb_ids",
        "skill_ids",
        "artifact_ids",
        "guardrail_ids",
    }
    tool_resource_fields = resource_fields - {"guardrail_ids"}
    raw_tool_ids = updates.pop("tool_ids", None)
    raw_kb_ids = updates.pop("kb_ids", None)
    raw_skill_ids = updates.pop("skill_ids", None)
    raw_artifact_ids = updates.pop("artifact_ids", None)
    raw_guardrail_ids = updates.pop("guardrail_ids", None)
    raw_tool_approval_overrides = updates.pop("tool_approval_overrides", None)

    try:
        if "llm_config" in updates:
            updates["llm_config"] = apply_llm_config_update(
                existing_agent.llm_config,
                updates["llm_config"],
            )
        new_tool_ids = (
            await validate_tool_ids(db, raw_tool_ids, agent_id=agent_id) if "tool_ids" in resource_fields else None
        )
        new_kb_ids = (
            await validate_knowledge_base_ids(
                db,
                raw_kb_ids,
                agent_id=agent_id,
                authorize_assignment=authorize_kb_assignment,
            )
            if "kb_ids" in resource_fields
            else None
        )
        new_skill_ids = await validate_skill_ids(db, raw_skill_ids) if "skill_ids" in resource_fields else None
        new_artifact_ids = (
            await validate_artifact_ids(db, raw_artifact_ids, agent_id=agent_id)
            if "artifact_ids" in resource_fields
            else None
        )
        new_guardrail_ids = (
            await validate_guardrail_ids(db, raw_guardrail_ids, agent_id=agent_id)
            if "guardrail_ids" in resource_fields
            else None
        )
    except ReasoningNotSupportedError:
        raise
    except (InvalidToolAssignmentsError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    updates.pop("mention_type_keys", None)
    if mention_type_keys_was_set and new_mention_type_keys is not None:
        await _validate_agent_mention_type_keys(db, new_mention_type_keys)

    metadata_updates: dict[str, Any] = {}
    metadata_deletes: set[str] = set()
    if "icon_color" in updates:
        metadata_updates["icon_color"] = updates.pop("icon_color")
    if mention_type_keys_was_set and new_mention_type_keys is None:
        metadata_deletes.add(AGENT_MENTION_TYPE_KEYS_METADATA_KEY)
    elif new_mention_type_keys is not None:
        metadata_updates[AGENT_MENTION_TYPE_KEYS_METADATA_KEY] = new_mention_type_keys
    if metadata_updates or metadata_deletes:
        current_metadata = dict(existing_agent.metadata or {})
        for key in metadata_deletes:
            current_metadata.pop(key, None)
        current_metadata.update(metadata_updates)
        updates["metadata"] = current_metadata

    async with db.async_session_factory() as session:
        try:
            await lock_catalog_resource_assignments(
                session,
                knowledge_base_ids=new_kb_ids,
                skill_ids=new_skill_ids,
                artifact_ids=new_artifact_ids,
                tool_ids=new_tool_ids if "tool_ids" in resource_fields else None,
            )
            if "llm_config" in updates or updates.get("is_active") is True:
                await db.lock_agent_model_policy_in_session(session)
            if new_kb_ids is not None:
                new_kb_ids = await validate_knowledge_base_ids(
                    db,
                    raw_kb_ids,
                    agent_id=agent_id,
                    session=session,
                    lock_for_assignment=True,
                    authorize_assignment=authorize_kb_assignment,
                )
            tool_approval_overrides = validate_tool_approval_overrides(raw_tool_approval_overrides)
            updated_agent = await db.update_agent_configuration_in_session(
                session,
                agent_id,
                updates,
                tool_ids=new_tool_ids if "tool_ids" in resource_fields else None,
                kb_ids=new_kb_ids,
                skill_ids=new_skill_ids,
                artifact_ids=new_artifact_ids,
                guardrail_ids=new_guardrail_ids,
                tool_approval_overrides=tool_approval_overrides,
            )
        except RequiredToolError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ReasoningNotSupportedError:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if updated_agent is None:
            raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")
        await session.commit()

    await _invalidate_runtime_caches(agent_id, tools=bool(tool_resource_fields))

    agent = await get_agent_by_id(agent_id)
    resolved_agent_id = _resolve_agent_db_id(agent, agent_id)
    kb_ids, skill_ids, artifact_ids, guardrail_ids, tool_assignments = await _load_agent_resource_assignments(
        db,
        resolved_agent_id,
    )

    return _build_agent_config_response(
        agent,
        kb_ids,
        skill_ids,
        artifact_ids,
        guardrail_ids,
        tool_assignments,
    )


# =============================================================================
# AGENT MANAGEMENT
# =============================================================================


@router.get("/tools/catalog", response_model=list[ToolInfo])
async def list_global_tools(
    include_disabled: Annotated[
        bool, Query(description="Include tenant-global disabled tools for admin settings")
    ] = False,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """List tenant-global tools independent of per-agent assignment.

    The settings view also converges decorator-defined system tools into the
    tenant catalog before reading, so admin pages reflect newly registered code
    tools without waiting for a separate bootstrap pass.
    """
    await _require_agent_control_plane_admin(current_user)
    await _ensure_tool_catalog_for_settings()

    return await _list_global_tools(include_disabled=include_disabled)


async def _list_global_tools(*, include_disabled: bool):
    runtime_snapshot = {tool.name: tool for tool in tool_registry.list_all_tools()}
    db = await get_database()
    async with db.async_session_factory() as session:
        persisted_tools = await ToolService.list_tools(
            include_system=True,
            include_inactive=include_disabled,
            catalog_only=True,
            session=session,
            catalog_runtime_names=list(runtime_snapshot),
        )
        agents_by_tool_id = (
            await _active_agents_by_tool_id(tool_ids=[row.id for row in persisted_tools], session=session)
            if any(row.is_active for row in persisted_tools)
            else {}
        )
        resource_graph = await read_skill_dependency_graph(session)
        # Fail-open lookup: keep it last on the lease (see _mcp_server_name_map).
        mcp_server_names = (
            await _mcp_server_name_map(session=session)
            if any(row.source == MCP_SERVER_TOOL_SOURCE for row in persisted_tools)
            else {}
        )
    catalog_tools: list[tuple[Any, ToolData]] = []
    for persisted in persisted_tools:
        if not is_tool_exposed_in_catalog(persisted.name):
            continue
        if not _belongs_in_global_tool_catalog(persisted):
            continue
        try:
            runtime_tool = runtime_snapshot.get(persisted.name)
            if runtime_tool is None:
                runtime_tool = _runtime_tool_from_catalog_row(persisted)
        except ValueError as exc:
            logger.warning(f"Skipping global tool '{persisted.name}' with invalid runtime config: {exc}")
            continue
        if runtime_tool is None:
            continue
        catalog_tools.append((runtime_tool, persisted))

    runtime_tools = [runtime_tool for runtime_tool, _persisted in catalog_tools]
    integration_availability_by_tool_name = await _tool_integration_availability_map_for_response(runtime_tools)
    tool_infos: list[ToolInfo] = []
    for runtime_tool, persisted in catalog_tools:
        tool_infos.append(
            await _build_tool_info(
                runtime_tool,
                None,
                None,
                enabled=bool(persisted.is_active),
                persisted_tool=persisted,
                mcp_server_names=mcp_server_names,
                assigned_agents=agents_by_tool_id.get(persisted.id, []),
                integration_availability_by_tool_name=integration_availability_by_tool_name,
                resource_graph=resource_graph,
            )
        )

    return sorted(tool_infos, key=lambda tool: tool.display_name.lower())


@router.get("/tools/catalog/summaries", response_model=list[ToolSummary])
async def list_global_tool_summaries(
    include_disabled: Annotated[bool, Query()] = False,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_agent_control_plane_admin(current_user)
    await _ensure_tool_catalog_for_settings()
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = await ToolService.list_catalog_metadata(include_inactive=include_disabled, session=session)
        assignments = (
            await _active_agents_by_tool_id(tool_ids=[row.id for row in rows], session=session)
            if any(row.is_active for row in rows)
            else {}
        )
        # Fail-open lookup: keep it last on the lease (see _mcp_server_name_map).
        server_names = (
            await _mcp_server_name_map(session=session)
            if any(row.source == MCP_SERVER_TOOL_SOURCE for row in rows)
            else {}
        )
    summaries = []
    for row in rows:
        if not is_tool_exposed_in_catalog(row.name):
            continue
        runtime = tool_registry.get_tool(row.name)
        if runtime is None and row.source == SYSTEM_TOOL_SOURCE:
            continue
        try:
            approval = _catalog_approval_config_from_persisted(row, tool_name=row.name)
        except HTTPException as exc:
            if runtime is not None or not isinstance(row.configuration, dict):
                raise
            # The full list drops a runtime-less row whose approval config cannot build a tool.
            logger.warning(f"Skipping global tool '{row.name}' with invalid runtime config: {exc.detail}")
            continue
        if approval is _UNSET:
            if runtime is None:
                requires_approval = row.default_requires_approval
            else:
                approval = getattr(runtime, "approval_config", None)
                requires_approval = approval.enabled if isinstance(approval, ApprovalConfig) else False
        else:
            requires_approval = approval.enabled if isinstance(approval, ApprovalConfig) else False
        config = row.configuration
        if row.is_custom_api:
            from framework.integrations.custom_api_runtime import CustomApiTool

            label, group, tags, icon, icon_variant, icon_color = (
                None,
                CustomApiTool.CATALOG_GROUP,
                [],
                CustomApiTool.CATALOG_ICON,
                None,
                None,
            )
        else:
            label, group, tags, icon, icon_variant, icon_color = (
                config.get("display_name"),
                config.get("group", "MCP" if row.source == MCP_SERVER_TOOL_SOURCE else None),
                config.get("tags"),
                config.get("icon"),
                config.get("icon_variant"),
                config.get("icon_color"),
            )
        server_id = _mcp_server_id_for_tool(runtime, row) if row.source == MCP_SERVER_TOOL_SOURCE else None
        summaries.append(
            ToolSummary(
                id=row.id,
                name=row.name,
                display_name=resolve_tool_display_name(
                    name=row.name,
                    decorator_label=getattr(runtime, "label", label),
                ),
                description=(
                    (row.description or f"Executable: {row.name}")
                    if runtime is None
                    else (getattr(runtime, "description", None) or "")
                ),
                group=getattr(runtime, "group", group),
                tags=getattr(runtime, "tags", tags) or [],
                icon=getattr(runtime, "icon", icon or Tool._default_icon),
                icon_variant=getattr(runtime, "icon_variant", icon_variant),
                icon_color=getattr(runtime, "icon_color", icon_color),
                requires_approval=requires_approval,
                enabled=row.is_active,
                source=row.source,
                created_by_user_id=row.created_by_user_id,
                default_for_new_agent=is_default_for_new_agent(row.name),
                required_for=list(required_for_resource_labels(row.name)),
                agents=assignments.get(row.id, []),
                mcp_server_id=server_id,
                mcp_server_name=server_names.get(server_id) if server_id else None,
            )
        )
    return sorted(summaries, key=lambda tool: tool.display_name.lower())


@router.get("/tools/catalog/{tool_identifier}", response_model=ToolInfo)
async def get_global_tool_detail(
    tool_identifier: UUID,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    catalog_id = str(tool_identifier)
    await _require_agent_control_plane_admin(current_user)
    await _ensure_tool_catalog_for_settings()
    db = await get_database()
    async with db.async_session_factory() as session:
        persisted = await ToolService.get_tool(catalog_id, session=session)
        if persisted is None or not _belongs_in_global_tool_catalog(persisted):
            raise HTTPException(status_code=404, detail="Tool not found in catalog")
        _require_catalog_exposed_tool(persisted.name, catalog_id)
        assignments = await _active_agents_by_tool_id(catalog_id, session=session)
        resource_graph = await read_skill_dependency_graph(session)
        # Fail-open lookup: keep it last on the lease (see _mcp_server_name_map).
        server_names = await _mcp_server_name_map(session=session) if persisted.source == MCP_SERVER_TOOL_SOURCE else {}
    try:
        runtime_tool = _runtime_tool_from_catalog_row(persisted)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=redact_text(str(exc), max_chars=500)) from exc
    if runtime_tool is None:
        raise HTTPException(status_code=404, detail="Tool not available in runtime catalog")
    return await _build_tool_info(
        runtime_tool,
        None,
        None,
        enabled=persisted.is_active,
        persisted_tool=persisted,
        mcp_server_names=server_names,
        assigned_agents=assignments.get(persisted.id, []),
        resource_graph=resource_graph,
    )


@router.patch("/tools/catalog/{tool_identifier}/enabled", response_model=ToolInfo)
async def update_global_tool_enabled(
    update: ToolAvailabilityUpdate,
    tool_identifier: str = Path(..., description="The tool ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Enable or disable a tool for the whole tenant environment."""
    await _require_agent_control_plane_admin(current_user)
    require_tool_scope_for_machine(current_user, "tools:write")
    await _ensure_tool_catalog_for_settings()

    persisted, _runtime_tool = await _resolve_global_tool_for_enablement(tool_identifier)

    try:
        updated = await ToolService.set_tool_active(persisted.id, update.enabled)
    except RequiredToolError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")

    await _invalidate_runtime_caches(tools=True)

    try:
        runtime_tool = _runtime_tool_from_catalog_row(updated)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Tool '{tool_identifier}' cannot be loaded: {exc}") from exc
    if runtime_tool is None:
        raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' is not available in the runtime catalog")

    # The SPA merges this response into its catalog row, so ``agents`` must
    # carry the same active assignments the GET list reports.
    agents_by_tool_id = await _active_agents_by_tool_id(updated.id)
    return await _build_tool_info(
        runtime_tool,
        None,
        None,
        enabled=bool(updated.is_active),
        persisted_tool=updated,
        assigned_agents=agents_by_tool_id.get(updated.id, []),
        resource_graph=await _read_skill_dependency_graph(),
    )


@router.put("/tools/catalog/{tool_identifier}/approval", response_model=ToolInfo)
async def update_global_tool_approval(
    update: ToolApprovalUpdate,
    tool_identifier: str = Path(..., description="The tool ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Update tenant-global approval defaults for a catalog tool."""
    await _require_agent_control_plane_admin(current_user)
    require_tool_scope_for_machine(current_user, "tools:approve-config")
    await _ensure_tool_catalog_for_settings()

    persisted, _runtime_tool = await _resolve_global_tool_for_enablement(tool_identifier)

    try:
        updated = await ToolService.set_tool_approval_config(
            persisted.id,
            require_approval=update.enabled,
            approval_timeout=update.timeout_seconds,
        )
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")

    await _invalidate_runtime_caches(tools=True)

    try:
        runtime_tool = _runtime_tool_from_catalog_row(updated)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Tool '{tool_identifier}' cannot be loaded: {exc}") from exc
    if runtime_tool is None:
        raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' is not available in the runtime catalog")

    # The SPA merges this response into its catalog row, so ``agents`` must
    # carry the same active assignments the GET list reports.
    agents_by_tool_id = await _active_agents_by_tool_id(updated.id)
    return await _build_tool_info(
        runtime_tool,
        None,
        None,
        enabled=bool(updated.is_active),
        persisted_tool=updated,
        assigned_agents=agents_by_tool_id.get(updated.id, []),
        resource_graph=await _read_skill_dependency_graph(),
    )


@router.delete("/tools/catalog/{tool_identifier}", response_model=MessageResponse)
async def delete_catalog_tool(
    tool_identifier: str = Path(..., description="The tool ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Permanently delete a persisted custom tool from the tenant catalog.

    A custom tool's creator or a tenant admin may delete it. Only ``custom``
    tools are user-owned; system/MCP/toolkit tools are not deletable here.
    """
    require_tool_scope_for_machine(current_user, "tools:write")

    persisted = await _resolve_persisted_user_tool_for_delete(tool_identifier)
    _require_catalog_exposed_tool(persisted.name, tool_identifier)
    await _require_custom_tool_delete_permission(current_user, persisted)
    await _delete_persisted_user_tool_if_unassigned(persisted)
    await _invalidate_runtime_caches(tools=True)
    return MessageResponse(message=f"Tool '{persisted.name}' deleted")


async def _available_child_count(
    agent_id: str, parent_name: str, children: Sequence[ActiveSubAgentRelationship], principal: AuthenticatedPrincipal
) -> int:
    from framework.agents.access import agent_is_accessible

    children = [child for child in children if agent_is_accessible(child.child_name, principal)]
    if not AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED:
        return len(children)
    try:
        count = 0
        for child in children:
            if await agent_available_for_integrations(child.child_name, parent_agent_name=parent_name):
                count += 1
        return count
    except (*DATABASE_UNAVAILABLE_ERRORS, ValueError) as exc:
        # Availability ran inside the registry build before metadata reads were
        # split out. Preserve its retryable error after returning the lease.
        reason = "build" if isinstance(exc, ValueError) else "load"
        raise AgentRegistryUnavailable(
            f"Agent registry could not {reason} the requested agent.",
            operation="get_agent_by_id",
            agent_id=agent_id,
        ) from exc


@router.get("/{id}", response_model=AgentInfo)
async def get_agent_info(
    id: str = Path(..., description="The agent ID"), current_user: AuthenticatedPrincipal = Depends(get_current_user)
):
    """Get basic information about an agent."""
    db = await get_database()
    async with agent_metadata_lease(db, id) as session:
        agent = await get_active_agent_catalog_entry(id, session=session)
        assert agent.config.id is not None
        agent_id = agent.config.id
        assignments = await get_active_agent_tool_assignments(db, [agent_id], session=session)
        children = (await get_active_sub_agent_relationships(db, [agent_id], session=session))[agent_id]
        overrides = await get_agent_display_name_overrides(session=session)
    return await _build_agent_info(
        agent,
        agent_id,
        require_active_agent_tool_assignments(assignments, agent_id),
        tenant_override=overrides.get(agent.name),
        sub_agent_count=await _available_child_count(agent_id, agent.name, children, current_user),
    )


@router.delete("/{id}")
async def remove_agent(
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """
    Delete an agent from the database.

    This will permanently remove the agent and invalidate any cached instances.
    System agents (MainAgent, MeetingsAgent, etc.) are protected
    and cannot be deleted.
    """
    await _require_agent_control_plane_admin(current_user)
    db = await get_database()
    agent = await db.get_agent(id)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Agent with ID '{id}' not found")

    if agent.is_system_agent:
        raise HTTPException(status_code=403, detail=f"Cannot delete system agent '{id}'. System agents are protected.")

    success = await db.delete_agent(id)

    if not success:
        raise HTTPException(status_code=500, detail=f"Failed to delete agent '{id}'")

    registry = get_agent_registry()
    await registry.invalidate_cache(id)

    logger.info(f"Deleted agent: {agent.name} ({id})")

    return {"message": f"Agent '{agent.name}' deleted successfully", "agent_id": id}


@router.get("/{id}/config", response_model=AgentConfigResponse)
async def get_agent_config(
    id: str,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),  # noqa: ARG001 — router auth plus explicit schema
    http_request: Request = None,
) -> AgentConfigResponse:
    """Get complete agent configuration."""
    db = await get_database()
    async with agent_metadata_lease(db, id) as session:
        agent = await get_active_agent_catalog_entry(id, session=session)
        assert agent.config.id is not None
        agent_id = agent.config.id
        kb_ids, skill_ids, artifact_ids, guardrail_ids, tool_assignments = await _load_agent_resource_assignments(
            db, agent_id, session=session
        )
        children = (await get_active_sub_agent_relationships(db, [agent_id], session=session))[agent_id]
        kb_ids = await visible_knowledge_base_ids(http_request, current_user, kb_ids, session=session)
    return _build_agent_config_response(
        agent,
        kb_ids,
        skill_ids,
        artifact_ids,
        guardrail_ids,
        tool_assignments,
        sub_agent_count=await _available_child_count(agent_id, agent.name, children, current_user),
    )


@router.patch("/{id}/config", response_model=AgentConfigResponse)
async def patch_agent_config(
    config_update: AgentConfigUpdate,
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    http_request: Request = None,
) -> AgentConfigResponse:
    """
    Update main agent configuration (partial update, authenticated).

    Allows updating agent-owned settings and resource assignments. Prompt composition is managed by Prompt Builder.
    Requires authentication.
    """
    await _require_agent_control_plane_admin(current_user)
    before = await get_agent_config(id, current_user, http_request)
    response = await _apply_agent_config_updates(
        id,
        config_update,
        authorize_kb_assignment=await knowledge_base_assignment_authorizer(http_request, current_user),
    )
    response.kb_ids = await visible_knowledge_base_ids(http_request, current_user, response.kb_ids)
    await record_audit_event(
        tenant_name=current_user.tenant_name,
        actor_user_id=current_user.user_id,
        actor_principal_type=current_user.principal_type,
        action="agent.config.update",
        resource_type="agent",
        resource_id=id,
        before=before.model_dump(mode="json"),
        after=response.model_dump(mode="json"),
    )
    return response


# =============================================================================
# TOOL MANAGEMENT
# =============================================================================


@router.get("/{id}/tools", response_model=list[ToolInfo])
async def list_tools(
    id: str = Path(..., description="The agent ID"),
    include_disabled: Annotated[
        bool, Query(description="Include disabled tool assignments for admin settings")
    ] = False,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """List the agent's direct tool assignments."""
    if include_disabled:
        await _require_agent_control_plane_admin(current_user)

    catalog = await _read_tool_catalogs(id, include_resource_graph=True)
    entries, assignment_sets, resource_graph = (
        catalog.entries,
        catalog.assignments,
        catalog.require_resource_graph(),
    )
    agent, assignment_statuses = entries[id], assignment_sets[id]
    agent_id = id
    manager = await _materialize_tool_catalog(agent, assignment_statuses)
    visible_runtime_tools = [tool for tool in manager.tools.values() if is_tool_exposed_in_catalog(tool.name)]
    enabled_names = {tool.name for tool in visible_runtime_tools}
    unloaded_assignments = {
        name: assignment
        for name, assignment in assignment_statuses.items()
        if include_disabled and name not in enabled_names and is_tool_exposed_in_catalog(name)
    }
    unloaded_tools = _runtime_tools_for_unloaded_assignments(unloaded_assignments)

    all_tools = [*visible_runtime_tools, *unloaded_tools]
    if any(_mcp_server_id_for_tool(tool, assignment_statuses[tool.name].persisted_tool) for tool in all_tools):
        mcp_server_names, integration_availability_by_tool_name = await asyncio.gather(
            _mcp_server_name_map(),
            _tool_integration_availability_map_for_response(all_tools),
        )
    else:
        mcp_server_names = {}
        integration_availability_by_tool_name = await _tool_integration_availability_map_for_response(all_tools)
    tool_infos: list[ToolInfo] = []
    for tool in all_tools:
        assignment = assignment_statuses.get(tool.name)
        tool_infos.append(
            await _build_tool_info(
                tool,
                agent,
                agent_id,
                enabled=assignment.enabled if assignment is not None else True,
                assignment_enabled=assignment.assignment_enabled if assignment is not None else None,
                runtime_available=tool.name in enabled_names,
                assignment_config=assignment.config if assignment is not None else None,
                persisted_tool=assignment.persisted_tool if assignment is not None else None,
                mcp_server_names=mcp_server_names,
                integration_availability_by_tool_name=integration_availability_by_tool_name,
                tool_manager=manager,
                resource_graph=resource_graph,
            )
        )
    return tool_infos


@router.get("/{id}/tools/{tool_identifier}", response_model=ToolInfo)
async def get_tool_info(
    id: str = Path(..., description="The agent ID"),
    tool_identifier: str = Path(..., description="The tool ID"),
):
    """Get detailed information about a specific tool."""
    catalog = await _read_tool_catalogs(id, include_resource_graph=True, tool_identifier=tool_identifier)
    entries, assignment_sets, persisted = catalog.entries, catalog.assignments, catalog.persisted
    agent = entries[id]
    manager = await _materialize_tool_catalog(agent, assignment_sets[id])
    tool = manager.get_tool(persisted.name) if persisted is not None else manager.get_tool_by_id(tool_identifier)
    if not tool:
        raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
    _require_tool_entry(tool, tool_identifier)
    _require_catalog_exposed_tool(tool.name, tool_identifier)

    agent_id = id
    assignment = assignment_sets[id].get(tool.name)
    return await _build_tool_info(
        tool,
        agent,
        agent_id,
        tool_manager=manager,
        enabled=assignment.enabled if assignment is not None else True,
        assignment_enabled=assignment.assignment_enabled if assignment is not None else None,
        assignment_config=assignment.config if assignment is not None else None,
        persisted_tool=persisted if persisted is not None else (assignment.persisted_tool if assignment else None),
        resource_graph=catalog.require_resource_graph(),
    )


@router.put("/{id}/tools/{tool_identifier}/approval")
async def update_tool_approval(
    id: str,
    tool_identifier: str,
    update: ToolApprovalUpdate,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    await _require_agent_control_plane_admin(current_user)
    require_tool_scope_for_machine(current_user, "tools:approve-config")
    agent = await get_agent_by_id(id)
    tool, _persisted = await _resolve_tool_for_enablement(agent, tool_identifier)
    if not tool:
        raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
    _require_tool_entry(tool, tool_identifier)
    _require_catalog_exposed_tool(tool.name, tool_identifier)

    agent_id = _resolve_agent_db_id(agent, id)
    db = await get_database()
    assignment_statuses = await _get_agent_tool_assignments(agent_id)
    assignment = assignment_statuses.get(tool.name)
    if assignment is None:
        raise HTTPException(status_code=404, detail=f"Tool assignment '{tool.name}' not found for agent '{agent_id}'")

    persisted = await db.update_agent_tool_config(
        agent_id,
        assignment.tool_id,
        {
            "require_approval": update.enabled,
            "approval_timeout": update.timeout_seconds,
        },
    )
    if not persisted:
        raise HTTPException(status_code=404, detail=f"Tool assignment '{tool.name}' not found for agent '{agent_id}'")

    override = ApprovalConfig(enabled=True, timeout_seconds=update.timeout_seconds) if update.enabled else None
    if agent.tool_manager.get_tool(tool.name):
        agent.tool_manager.set_approval_override(tool.name, override)

    await _invalidate_runtime_caches(agent_id)

    return {
        "success": True,
        "requires_approval": update.enabled,
    }


@router.put("/{id}/tools/{tool_identifier}/config", response_model=ToolInfo)
async def update_tool_assignment_config(
    update: ToolAssignmentConfigUpdate,
    id: str = Path(..., description="The agent ID"),
    tool_identifier: str = Path(..., description="The tool ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Update per-agent runtime config for an assigned tool."""
    await _require_agent_control_plane_admin(current_user)
    require_tool_scope_for_machine(current_user, "tools:write")
    agent = await get_agent_by_id(id)
    tool, persisted = await _resolve_tool_for_enablement(agent, tool_identifier)
    if tool is None:
        raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
    _require_tool_entry(tool, tool_identifier)
    _require_catalog_exposed_tool(tool.name, tool_identifier)

    agent_id = _resolve_agent_db_id(agent, id)
    db = await get_database()
    assignment_statuses = await _get_agent_tool_assignments(agent_id)
    assignment = assignment_statuses.get(tool.name)
    if assignment is None:
        raise HTTPException(status_code=404, detail=f"Tool assignment '{tool.name}' not found for agent '{agent_id}'")

    config_patch = update.model_dump(exclude_unset=True)
    if "approval_timeout" in config_patch and "require_approval" not in config_patch:
        current_requires_approval = assignment.config.get("require_approval", False)
        if not isinstance(current_requires_approval, bool):
            raise HTTPException(
                status_code=500,
                detail=f"agent_tools.config.require_approval for tool '{tool.name}' must be a boolean",
            )
        config_patch["require_approval"] = current_requires_approval
    merged_config = {**assignment.config, **config_patch}
    _apply_assignment_runtime_config(agent.tool_manager, tool.name, merged_config)

    persisted_update = await db.update_agent_tool_config(agent_id, assignment.tool_id, config_patch)
    if not persisted_update:
        raise HTTPException(status_code=404, detail=f"Tool assignment '{tool.name}' not found for agent '{agent_id}'")

    await _invalidate_runtime_caches(agent_id)
    refreshed_assignments = await _get_agent_tool_assignments(agent_id)
    refreshed_assignment = refreshed_assignments.get(tool.name, assignment)
    return await _build_tool_info(
        tool,
        agent,
        agent_id,
        enabled=refreshed_assignment.enabled,
        assignment_enabled=refreshed_assignment.assignment_enabled,
        assignment_config=refreshed_assignment.config,
        persisted_tool=persisted or refreshed_assignment.persisted_tool,
        resource_graph=await _read_skill_dependency_graph(),
    )


@router.patch("/{id}/tools/{tool_identifier}/enabled", response_model=ToolInfo)
async def update_tool_enabled(
    update: ToolAvailabilityUpdate,
    id: str = Path(..., description="The agent ID"),
    tool_identifier: str = Path(..., description="The tool ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Enable or disable a tool assignment for an agent without deleting the tool."""
    await _require_agent_control_plane_admin(current_user)
    require_tool_scope_for_machine(current_user, "tools:write")
    agent = await get_agent_by_id(id)
    tool, persisted = await _resolve_tool_for_enablement(agent, tool_identifier)
    if tool is None:
        raise HTTPException(
            status_code=404, detail=f"Tool '{tool_identifier}' not found; tool_identifier must be the tool's ID"
        )
    _require_tool_entry(tool, tool_identifier)
    _require_catalog_exposed_tool(tool.name, tool_identifier)
    agent_id = _resolve_agent_db_id(agent, id)
    db = await get_database()
    assignment_statuses = await _get_agent_tool_assignments(agent_id)
    assignment = assignment_statuses.get(tool.name)
    if update.enabled:
        if assignment is not None and not assignment.tool_enabled:
            raise HTTPException(
                status_code=409,
                detail=f"Tool '{tool.name}' is disabled globally and cannot be enabled for an individual agent",
            )
        if persisted is not None and not persisted.is_active:
            raise HTTPException(
                status_code=409,
                detail=f"Tool '{tool.name}' is disabled globally and cannot be enabled for an individual agent",
            )
    _require_tool_assignment_scope(
        agent=agent,
        agent_id=agent_id,
        tool_name=tool.name,
        assignments=assignment_statuses,
        allow_active_catalog_tool=bool(update.enabled and persisted is not None and persisted.is_active),
    )

    try:
        if update.enabled:
            await db.assign_tool_to_agent(agent_id, persisted.id if persisted is not None else tool.id)
            if not agent.tool_manager.get_tool(tool.name):
                agent.register_tool(tool)
        else:
            tool_id = (
                assignment.tool_id if assignment is not None else persisted.id if persisted is not None else tool.id
            )
            await db.unassign_tool_from_agent(agent_id, tool_id)
            agent.tool_manager.remove_tool(tool.name)
    except RequiredToolError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    await _invalidate_runtime_caches(agent_id, tools=True)

    assignment_statuses = await _get_agent_tool_assignments(agent_id)
    assignment = assignment_statuses.get(tool.name)
    return await _build_tool_info(
        tool,
        agent,
        agent_id,
        enabled=assignment.enabled if assignment is not None else update.enabled,
        assignment_enabled=assignment.assignment_enabled if assignment is not None else update.enabled,
        assignment_config=assignment.config if assignment is not None else None,
        persisted_tool=assignment.persisted_tool if assignment is not None else persisted,
        resource_graph=await _read_skill_dependency_graph(),
    )


# =============================================================================
# TOOL REGISTRATION
# =============================================================================


@router.post("/{id}/tools/validate")
async def validate_tool_draft(
    request: dict[str, Any],
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> dict[str, Any]:
    """Check registration structure without executing, persisting, or assigning a tool."""
    from framework.tools.draft import ToolDraftContent

    await _require_agent_control_plane_admin(current_user)
    require_tool_scope_for_machine(current_user, "tools:write")
    try:
        registration = ToolRegistrationRequest.model_validate(request)
        ToolDraftContent.model_validate(
            {key: value for key, value in request.items() if key in ToolDraftContent.model_fields}
        )
    except ValidationError as exc:
        return {
            "valid": False,
            "errors": [{"field": str(error["loc"][0]), "message": redact_text(error["msg"])} for error in exc.errors()],
        }
    try:
        _require_catalog_exposed_tool(registration.name, registration.name)
        if registration.secure_execution is not True:
            raise HTTPException(status_code=422, detail="Custom tools must use secure_execution=true")
        await asyncio.to_thread(_resolve_tool_registration_runtime, registration)
    except HTTPException as exc:
        if exc.status_code == 503:
            return {"valid": False, "unavailable": True, "errors": [], "message": str(exc.detail)}
        if exc.status_code != 422:
            raise
        message = str(exc.detail)
        field = "args_schema" if "args_schema" in message else "function_code"
        return {"valid": False, "errors": [{"field": field, "message": redact_text(message)}]}
    return {"valid": True, "errors": [], "execution_tested": False}


@router.post("/{id}/tools")
async def register_tool(
    request: ToolRegistrationRequest,
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """
    Create and register a new tool with an agent.

    Tool will be saved to database and survive server restarts.
    """
    await _require_agent_control_plane_admin(current_user)
    require_tool_scope_for_machine(current_user, "tools:write")
    _require_catalog_exposed_tool(request.name, request.name)

    runtime_fields = _resolve_tool_registration_runtime(request)

    if request.secure_execution is not True:
        raise HTTPException(status_code=422, detail="Custom tools must use secure_execution=true")

    agent_db_id = await _resolve_persisted_agent_db_id(id)
    primary_agent = await get_agent_by_id(id)

    create_kwargs = {
        "user_id": current_user.user_id,
        "name": request.name,
        "description": request.description,
        "function_code": request.function_code,
        "parameters": request.parameters,
        "tags": request.tags,
        "group": request.group,
        "icon": request.icon,
        "icon_type": request.icon_type,
        "icon_color": request.icon_color,
        "icon_variant": request.icon_variant,
        "animation_type": request.animation_type,
        "timeline_source": request.timeline_source,
        "show_in_timeline": request.show_in_timeline,
        "show_in_panel": request.show_in_panel,
        "args_schema": runtime_fields.get("args_schema", request.args_schema),
        "param_descriptions": runtime_fields.get("param_descriptions", request.param_descriptions),
        "secure_execution": True,
        "sandbox_mode": runtime_fields["sandbox_mode"],
        "execution_timeout": request.execution_timeout,
        "llm_usage": request.llm_usage,
        "credentials": request.credentials,
        "client_dependencies": request.client_dependencies,
        "require_approval": request.require_approval,
        "evictable": request.evictable,
        "auth": request.auth,
        "supports_async": runtime_fields.get("supports_async", request.supports_async),
        "integration_dependencies": runtime_fields.get("integration_dependencies"),
        "network_allowlist": runtime_fields.get("network_allowlist"),
        "export_name": runtime_fields.get("export_name"),
        "param_names": runtime_fields.get("param_names"),
    }

    # Create tool in database first (with persistence). The ``tools.name``
    # column has a unique constraint, so duplicate
    # names raise ``IntegrityError`` at commit time. Surface that as a
    # 409 instead of letting the generic 500 handler eat it — callers
    # need to know the conflict is on the name, not a server failure.
    try:
        tool_data = await ToolService.create_tool(**create_kwargs)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except IntegrityError as exc:
        if sqlstate(exc) != PG_UNIQUE_VIOLATION:
            raise
        existing = await ToolService.get_tool_by_name(request.name, include_inactive=True)
        if (
            existing is not None
            and (existing.metadata or {}).get(TOOL_INACTIVE_REASON_KEY) == TOOL_INACTIVE_REASON_DELETED
        ):
            try:
                tool_data = await ToolService.replace_deleted_user_tool(existing.id, **create_kwargs)
            except (TypeError, ValueError) as replace_exc:
                raise HTTPException(status_code=422, detail=str(replace_exc)) from replace_exc
            except IntegrityError as replace_exc:
                if sqlstate(replace_exc) != PG_UNIQUE_VIOLATION:
                    raise
                raise HTTPException(
                    status_code=409,
                    detail=f"A tool named '{request.name}' already exists in this tenant",
                ) from replace_exc
        else:
            raise HTTPException(
                status_code=409,
                detail=f"A tool named '{request.name}' already exists in this tenant",
            ) from exc

    if not request.assign_to_agent:
        tool = tool_runtime_from_data(tool_data)
        await _invalidate_runtime_caches(tools=True)
        return {
            "message": f"Tool '{request.name}' created without agent assignment",
            "tool_id": tool.id,
            "persisted_tool_id": tool_data.id,
            "persisted": True,
            "tool": (
                await _build_tool_info(
                    tool,
                    None,
                    None,
                    persisted_tool=tool_data,
                    assigned_agents=[],
                    resource_graph=await _read_skill_dependency_graph(),
                )
            ).model_dump(mode="json"),
        }

    # Persist the assignment and runtime registration after the tool row exists.
    # Roll back all partial state if assignment or runtime registration fails.
    db = await get_database()
    agent = primary_agent
    assignment_attempted = False
    runtime_registered = False
    try:
        assignment_attempted = True
        await db.assign_tool_to_agent(agent_db_id, tool_data.id)

        # Build runtime Tool from the persisted row so all create paths
        # (this endpoint + tenant lazy-load) produce identical instances.
        tool = tool_runtime_from_data(tool_data)
        agent.tool_manager.replace_tool(tool)
        runtime_registered = True
        await _invalidate_runtime_caches(tools=True)
    except Exception:
        if runtime_registered:
            agent.tool_manager.remove_tool(tool.name)
        if assignment_attempted:
            try:
                await db.unassign_tool_from_agent(agent_db_id, tool_data.id)
            except Exception:  # noqa: BLE001 - preserve the original failure
                logger.exception("Failed to roll back tool assignment for '%s'", tool_data.id)
        try:
            await ToolService.delete_tool(tool_data.id)
        except Exception:  # noqa: BLE001 - preserve the original failure
            logger.exception("Failed to roll back persisted tool '%s'", tool_data.id)
        raise

    logger.info(f"Registered tool '{request.name}' with agent '{id}' (persisted to DB)")
    return {
        "message": f"Tool '{request.name}' registered successfully with agent '{id}'",
        "tool_id": tool.id,
        "persisted_tool_id": tool_data.id,
        "persisted": True,
        "tool": (
            await _build_tool_info(
                tool,
                agent,
                agent_db_id,
                persisted_tool=tool_data,
                resource_graph=await _read_skill_dependency_graph(),
            )
        ).model_dump(mode="json"),
    }


# -----------------------------------------------------------------------------
# Tool Generation via LLM
# -----------------------------------------------------------------------------


@router.post("/{id}/tools/generate")
async def generate_tool_code(
    request: ToolGenerationRequest,
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> ToolGenerationResponse:
    """Generate one JavaScript/TypeScript Deno tool using the configured LLM service."""
    try:
        await _require_agent_control_plane_admin(current_user)
        require_tool_scope_for_machine(current_user, "tools:write")

        # Access LLM service via ServiceRegistry to align with existing design
        llm_service = ServiceRegistry.get("llm_service")

        # Build prompt using specification and optional inputs/output
        spec = request.specification.strip()
        if not spec:
            raise HTTPException(
                status_code=422,
                detail={
                    "error_type": "VALIDATION_ERROR",
                    "message": "Tool specification cannot be empty.",
                },
            )
        name_hint = f"\nDesired name: {request.name}" if request.name else ""
        desc_hint = f"\nDesired description: {request.description}" if request.description else ""
        inputs_hint = f"\nInputs (JSON): {request.inputs}" if request.inputs else ""
        output_hint = (
            f"\nOutput structure (JSON Schema): {request.output_structure}" if request.output_structure else ""
        )
        style_requirements = (
            "\nRequirements: exactly one exported JavaScript/TypeScript function with JSDoc @description and @param "
            "tags; do not export schema constants, helper functions, or other values; no imports; and a pure function "
            "body. Keep the JSON Schema in the response metadata, not in exported code. Use the desired name as the "
            "export name when supplied."
        )
        prompt = (
            "You are a senior engineer generating a JavaScript/TypeScript Deno tool function.\n"
            f"Specification:\n{spec}{name_hint}{desc_hint}{inputs_hint}{output_hint}{style_requirements}\n"
            "Return ONLY one exported function, including its JSDoc comment."
        )

        model = request.model or None
        temperature = request.temperature if request.temperature is not None else 0.3

        messages = []
        if request.system_prompt:
            messages.append({"role": "system", "content": request.system_prompt})
        messages.append({"role": "user", "content": prompt})

        # Call LLM (non-streaming)
        response = await llm_service.create_chat_completion(
            messages=messages,
            model=model or "openai/gpt-5.4",
            temperature=temperature,
            stream=False,
            # Pin background reasoning explicitly: this helper must never inherit a
            # chat-path reasoning default, whose change would silently move its
            # cost and latency budget.
            reasoning=background_reasoning_for_model(model or "openai/gpt-5.4"),
            tenant_id=current_user.tenant_name,
            allow_model_policy_fallback=request.model is None,
            context=LLMUsageContext(
                agent_name=SYSTEM_USAGE_AGENT_NAME,
                budget_context=current_user.runtime_budget_context,
            ),
        )
        content = response.choices[0].message.content if response.choices else None
        if not content:
            raise HTTPException(
                status_code=502,
                detail={
                    "error_type": "LLM_EMPTY_RESPONSE",
                    "message": "Tool generation model returned empty content.",
                },
            )

        code_text = content.strip()

        if not code_text:
            raise HTTPException(
                status_code=502,
                detail={
                    "error_type": "LLM_EMPTY_CODE",
                    "message": "Tool generation model did not return executable code.",
                },
            )

        from framework.tools.jsdoc_tool_parser import parse_sandbox_tools_from_source
        from framework.tools.sandbox.registration import DenoToolRegistrationError, resolve_deno_tool_registration

        try:
            discovered = parse_sandbox_tools_from_source(code_text)
            if len(discovered) != 1:
                raise ValueError("Generated source must contain exactly one exported function")
            generated = discovered[0]
            if request.name and request.name not in {generated.name, generated.export_name}:
                raise ValueError(
                    f"Generated export {generated.export_name!r} does not match requested name {request.name!r}"
                )
            resolved = resolve_deno_tool_registration(
                name=generated.name,
                description=request.description or generated.description,
                function_code=code_text,
                sandbox_mode="deno",
                export_name=generated.export_name,
            )
        except (DenoToolRegistrationError, ValueError) as e:
            raise HTTPException(
                status_code=422,
                detail={
                    "error_type": "TOOL_CODE_PARSE_ERROR",
                    "message": f"Generated JavaScript tool code is invalid: {e}",
                },
            ) from e

        return ToolGenerationResponse(
            function_code=code_text,
            name=generated.name,
            description=request.description or generated.description,
            icon=request.icon,
            tags=request.tags or [],
            group=request.group,
            args_schema=resolved.args_schema,
            export_name=resolved.export_name,
        )
    except ToolValidationError as e:
        raise HTTPException(status_code=422, detail=_tool_error_http_detail(e)) from e
    except ToolExecutionError as e:
        raise HTTPException(status_code=502, detail=_tool_error_http_detail(e)) from e
    except ToolError as e:
        raise HTTPException(status_code=400, detail=_tool_error_http_detail(e)) from e


# -----------------------------------------------------------------------------
# Tool Dry-run (Sandbox Execution)
# -----------------------------------------------------------------------------


@router.post("/{id}/tools/dry-run")
async def dry_run_tool(
    request: ToolDryRunRequest,
    id: str = Path(..., description="The agent ID"),  # noqa: ARG001 — route grouping only
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Execute provided tool code in a sandbox with arguments and return results (no registration)."""
    await _require_agent_control_plane_admin(current_user)
    require_tool_scope_for_machine(current_user, "tools:write")
    # Build a temporary Tool instance with secure execution enabled
    from framework.tools.jsdoc_tool_parser import JSDocToolParserError, parse_sandbox_tools_from_source
    from framework.tools.tool import Tool

    try:
        discovered = parse_sandbox_tools_from_source(request.function_code)
    except JSDocToolParserError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if len(discovered) != 1:
        raise HTTPException(status_code=422, detail="Dry-run source must contain exactly one exported function")

    dry_run_name = request.export_name or discovered[0].name
    runtime_fields = _resolve_tool_registration_runtime(
        ToolRegistrationRequest(
            name=dry_run_name,
            description="Temporary tool for dry-run",
            function_code=request.function_code,
            sandbox_mode=request.sandbox_mode,
            export_name=request.export_name,
            param_names=request.param_names,
            args_schema=request.args_schema,
            network_allowlist=request.network_allowlist,
            auth=request.auth,
            supports_async=request.supports_async,
        )
    )

    exec_timeout = request.execution_timeout if request.execution_timeout is not None else 10.0
    try:
        tool = Tool(
            name=dry_run_name,
            description="Temporary tool for dry-run",
            function_code=request.function_code,
            secure_execution=True,
            execution_timeout=exec_timeout,
            sandbox_mode="deno",
            args_schema=runtime_fields["args_schema"],
            supports_async=bool(runtime_fields.get("supports_async", False)),
            auth=request.auth,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    tool.runtime_configuration = {
        key: runtime_fields[key]
        for key in (
            "sandbox_mode",
            "export_name",
            "param_names",
            "network_allowlist",
            "args_schema",
            "integration_dependencies",
        )
        if key in runtime_fields and runtime_fields[key] is not None
    }

    # Validate and execute via the same secure path used by persisted tools.
    try:
        validated_args = tool._parse_and_validate_input(request.arguments or {})
        result = await tool._execute_securely(validated_args, None)  # type: ignore[arg-type]
    except ToolValidationError as e:
        raise HTTPException(status_code=422, detail=_tool_error_http_detail(e)) from e
    except ToolExecutionError as e:
        raise HTTPException(status_code=400, detail=_tool_error_http_detail(e)) from e
    except ToolError as e:
        raise HTTPException(status_code=400, detail=_tool_error_http_detail(e)) from e

    return {"success": True, "result": result}


@router.patch("/{id}/tools/{tool_identifier}", response_model=ToolInfo)
async def update_tool(
    request: ToolUpdateRequest,
    id: str = Path(..., description="The agent ID"),
    tool_identifier: str = Path(..., description="The tool ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Update a persistent user-created tool and increment its revision."""
    await _require_agent_control_plane_admin(current_user)
    require_tool_scope_for_machine(current_user, "tools:write")

    agent = await get_agent_by_id(id)
    agent_id = _resolve_agent_db_id(agent, id)
    persisted = await ToolService.get_tool(tool_identifier)
    if persisted is None:
        raise HTTPException(status_code=404, detail=f"Persistent tool '{tool_identifier}' not found")
    _require_catalog_exposed_tool(persisted.name, tool_identifier)
    runtime_tool = agent.tool_manager.get_tool(persisted.name)
    if not runtime_tool:
        raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
    _require_tool_entry(runtime_tool, tool_identifier)
    _require_can_mutate_persisted_tool(persisted)

    update_data = request.model_dump(exclude_unset=True)
    expected_revision = update_data.pop("expected_revision", None)
    # Capture presence before popping — "field not in payload" and
    # "field explicitly set to null" are different intents. Without this
    # distinction, `{"description": null}` (clear-the-description) gets
    # rejected as an empty update.
    description_provided = "description" in update_data
    function_code_provided = "function_code" in update_data
    description = update_data.pop("description", None)
    function_code = update_data.pop("function_code", None)
    # ``ToolUpdateRequest.secure_execution`` is ``bool | None``, so a
    # caller can send ``{"secure_execution": null}``. The previous
    # ``is False`` check let that bypass the guard: ``None is False`` is
    # ``False``, so the request fell through, the ``None`` landed in the
    # tool's config blob, and on read-back ``config.get("secure_execution",
    # True)`` returned ``None`` (key exists, default not used) — falsy,
    # so the tool ran outside the secure sandbox. Reject anything other
    # than ``True`` for an explicitly-provided value.
    if "secure_execution" in update_data and update_data["secure_execution"] is not True:
        raise HTTPException(status_code=422, detail="Custom tools must use secure_execution=true")
    # Omitted or null client_dependencies leaves existing dependencies unchanged.
    # Send [] to explicitly clear them.
    if update_data.get("client_dependencies") is None:
        update_data.pop("client_dependencies", None)
    # Omitted or null integration_dependencies leaves existing dependencies unchanged.
    # Send [] to explicitly clear them.
    if update_data.get("integration_dependencies") is None:
        update_data.pop("integration_dependencies", None)

    existing_configuration = dict(persisted.configuration or {})
    effective_description = description if description_provided else (persisted.description or "")
    effective_function_code = function_code if function_code_provided else (persisted.function_code or "")
    effective_sandbox_mode = update_data.get("sandbox_mode", existing_configuration.get("sandbox_mode"))
    effective_export_name = update_data.get("export_name", existing_configuration.get("export_name"))
    effective_param_names = update_data.get("param_names", existing_configuration.get("param_names"))
    effective_args_schema = update_data.get("args_schema")
    if "args_schema" not in update_data and not function_code_provided:
        effective_args_schema = existing_configuration.get("args_schema")
    effective_param_descriptions = update_data.get(
        "param_descriptions", existing_configuration.get("param_descriptions")
    )
    effective_network_allowlist = update_data.get("network_allowlist", existing_configuration.get("network_allowlist"))
    raw_integration_deps = update_data.get("integration_dependencies")
    if raw_integration_deps is None:
        effective_integration_dependencies = list(existing_configuration.get("integration_dependencies") or [])
    else:
        effective_integration_dependencies = raw_integration_deps
    effective_supports_async = update_data.get("supports_async", existing_configuration.get("supports_async", False))

    deno_runtime_fields = (
        "sandbox_mode",
        "export_name",
        "param_names",
        "args_schema",
        "param_descriptions",
        "network_allowlist",
        "integration_dependencies",
        "supports_async",
    )
    if effective_sandbox_mode != "deno" and (
        function_code_provided or any(key in update_data for key in deno_runtime_fields)
    ):
        raise HTTPException(
            status_code=422,
            detail="Legacy Python tools must be recreated as JavaScript/Deno tools before runtime fields can be edited",
        )

    config_keys = {
        "parameters",
        "tags",
        "group",
        "icon",
        "icon_type",
        "icon_color",
        "icon_variant",
        "animation_type",
        "args_schema",
        "param_descriptions",
        "secure_execution",
        "execution_timeout",
        "require_approval",
        "evictable",
        "auth",
        "supports_async",
        "llm_usage",
        "credentials",
        "client_dependencies",
        "sandbox_mode",
        "export_name",
        "param_names",
        "network_allowlist",
        "integration_dependencies",
    }
    configuration_patch = {key: update_data[key] for key in config_keys if key in update_data}

    should_resolve_runtime = (
        function_code_provided
        or any(key in update_data for key in deno_runtime_fields)
        or effective_sandbox_mode == "deno"
        or existing_configuration.get("sandbox_mode") == "deno"
    )
    if should_resolve_runtime and effective_function_code.strip():
        resolved_runtime = _resolve_tool_update_runtime(
            name=persisted.name,
            description=effective_description,
            function_code=effective_function_code,
            sandbox_mode=str(effective_sandbox_mode),
            export_name=effective_export_name,
            param_names=effective_param_names,
            args_schema=effective_args_schema,
            param_descriptions=effective_param_descriptions,
            integration_dependencies=effective_integration_dependencies,
            network_allowlist=effective_network_allowlist,
            supports_async=bool(effective_supports_async),
        )
        configuration_patch.update(resolved_runtime)

    if not description_provided and not function_code_provided and not configuration_patch:
        raise HTTPException(status_code=422, detail="No supported tool update fields were provided")

    try:
        updated_tool_data = await ToolService.update_tool(
            persisted.id,
            # Pass `_UNSET` for fields not in the payload so the SQL UPDATE
            # skips them; pass the actual value (including explicit `None`)
            # so the column is overwritten — including being cleared.
            description=description if description_provided else _UNSET,
            function_code=function_code if function_code_provided else _UNSET,
            configuration_patch=configuration_patch,
            expected_version=expected_revision,
        )
    except (TypeError, ValueError) as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e

    if updated_tool_data is None:
        raise HTTPException(status_code=404, detail=f"Persistent tool '{tool_identifier}' not found")

    updated_tool = tool_runtime_from_data(updated_tool_data)
    agent.tool_manager.replace_tool(updated_tool)

    await _invalidate_runtime_caches(tools=True)

    return await _build_tool_info(
        updated_tool,
        agent,
        agent_id,
        persisted_tool=updated_tool_data,
        resource_graph=await _read_skill_dependency_graph(),
    )


@router.delete("/{id}/tools/{tool_identifier}", response_model=MessageResponse)
async def unregister_tool(
    id: str = Path(..., description="The agent ID"),
    tool_identifier: str = Path(..., description="The tool ID"),
    permanent: Annotated[
        bool,
        Query(description="When true, also delete the persisted tool if it has no remaining agent assignments"),
    ] = False,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    """Disable a tool assignment for an agent."""
    await _require_agent_control_plane_admin(current_user)
    require_tool_scope_for_machine(current_user, "tools:write")
    agent = await get_agent_by_id(id)

    # Get the tool first to find its name for removal
    persisted = await ToolService.get_tool(tool_identifier)
    if persisted is not None:
        tool = agent.tool_manager.get_tool(persisted.name)
    else:
        tool = _get_runtime_tool_by_id(agent, tool_identifier)
    if not tool:
        raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
    _require_tool_entry(tool, tool_identifier)
    _require_catalog_exposed_tool(tool.name, tool_identifier)
    agent_id = _resolve_agent_db_id(agent, id)
    db = await get_database()
    try:
        await db.unassign_tool_from_agent(agent_id, persisted.id if persisted is not None else tool.id)
    except RequiredToolError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    success = agent.tool_manager.remove_tool(tool.name)
    if success:
        deleted = False
        if permanent:
            persisted_for_delete = persisted
            if persisted_for_delete is None:
                persisted_for_delete = await ToolService.get_tool_by_name(tool.name, include_inactive=True)
            if persisted_for_delete is not None:
                try:
                    await _delete_persisted_user_tool_if_unassigned(persisted_for_delete)
                    deleted = True
                except HTTPException as exc:
                    if exc.status_code != 409:
                        raise
        if deleted:
            await _invalidate_runtime_caches(tools=True)
        else:
            await _invalidate_runtime_caches(agent_id, tools=True)
        if deleted:
            return MessageResponse(message=f"Tool '{tool.name}' disabled for agent '{agent_id}' and deleted")
        return MessageResponse(message=f"Tool '{tool.name}' disabled for agent '{agent_id}'")
    else:
        raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
