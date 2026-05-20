# pyright: reportArgumentType=false
"""
Agent Management Endpoints.

This module contains endpoints for managing agents, tools, and sub-agents:
- GET agent info, config, and listings
- POST to register tools and sub-agents
- DELETE to remove tools and sub-agents
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import copy
from pathlib import Path as FilesystemPath
import re

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.shared import (
    AgentConfigResponse,
    AgentConfigUpdate,
    MessageResponse,
    ToolDryRunRequest,
    ToolGenerationRequest,
    ToolInfo,
    ToolPersistenceRequest,
    ToolRegistrationRequest,
    ToolUpdateRequest,
    _resolve_agent_db_id,
    config_to_dict,
    get_agent_by_id,
    get_agent_registry,
    get_sub_agent_by_id,
    logger,
)
from app.endpoints.tool_permissions import require_tool_scope
from app.middleware.auth0_middleware import Auth0User, get_current_user
from config.settings import local_development_features_enabled
from framework.agents.display_name import resolve_agent_display_name, resolve_tool_display_name
from framework.database.connection import get_database
from framework.exceptions import ToolError, ToolExecutionError, ToolValidationError
from framework.models.agent_models import AgentInfo
from framework.models.approval_models import ApprovalConfig
from framework.registry import tool_registry
from framework.security.redaction import redact_text, redact_value
from framework.services import ServiceRegistry
from framework.services.knowledge_base_assignments import (
    reconcile_agent_knowledge_bases,
    validate_knowledge_base_ids,
)
from framework.services.tenant_config_service import get_agent_display_name_override
from framework.utils.datetime_utils import utc_now_naive

# Router with authentication required for all routes
router = APIRouter(
    prefix="/agent",
    tags=["agent-management"],
    dependencies=[Depends(get_current_user)],
)

_SAFE_TOOL_MODULE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED_TOOL_MODULE_NAMES = {"__init__"}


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


def _get_tool_by_identifier(agent, tool_identifier: str):
    """Look up a tool by ID first, then by name."""
    return agent.tool_manager.get_tool_by_id(tool_identifier) or agent.tool_manager.get_tool(tool_identifier)


def _is_non_production_environment() -> bool:
    """Return true only when local tool-source persistence is explicitly allowed."""
    return local_development_features_enabled()


def _tool_module_name(request: ToolPersistenceRequest) -> str:
    """Build a safe Python module stem for a persisted user tool."""
    if request.module_name:
        module_name = request.module_name.strip()
        if module_name.endswith(".py"):
            module_name = module_name[:-3]
        if not _SAFE_TOOL_MODULE_RE.fullmatch(module_name):
            raise HTTPException(
                status_code=422,
                detail="module_name must be a Python identifier without path separators",
            )
        if module_name in _RESERVED_TOOL_MODULE_NAMES:
            raise HTTPException(status_code=422, detail=f"module_name {module_name!r} is reserved")
        return module_name

    normalized = re.sub(r"[^A-Za-z0-9_]+", "_", request.name.strip().lower()).strip("_")
    if not normalized:
        normalized = "user_tool"
    if normalized[0].isdigit():
        normalized = f"user_{normalized}"
    return normalized


def _resolve_user_tool_path(request: ToolPersistenceRequest) -> FilesystemPath:
    """Resolve the destination for a persisted tool and keep it inside tools/user."""
    tools_user_dir = (FilesystemPath(__file__).resolve().parents[2] / "tools" / "user").resolve()
    path = (tools_user_dir / f"{_tool_module_name(request)}.py").resolve()
    try:
        path.relative_to(tools_user_dir)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="module_name resolves outside tools/user") from exc
    return path


def _ensure_user_tool_package(tools_user_dir: FilesystemPath) -> None:
    """Create the user tools package so persisted modules are auto-discovered on restart."""
    tools_user_dir.mkdir(parents=True, exist_ok=True)
    init_path = tools_user_dir / "__init__.py"
    if not init_path.exists():
        init_path.write_text('"""User-created tool modules."""\n', encoding="utf-8")


def _build_agent_config_response(agent, kb_ids: list[str]) -> AgentConfigResponse:
    """Build an AgentConfigResponse from an agent instance and knowledge base IDs."""
    config = agent.config
    icon_color = getattr(agent, "icon_color", None) or getattr(config, "icon_color", None)
    return AgentConfigResponse(
        name=agent.name,
        description=agent.description,
        icon=agent.icon,
        icon_color=icon_color,
        llm_config=config_to_dict(config.llm_config),
        system_prompt=agent.system_prompt,
        custom_instructions=config.custom_instructions,
        additional_context=config.additional_context,
        max_turns=config.max_turns,
        voice=config.voice,
        style=config.style,
        enable_planning=config.enable_planning,
        enable_reflection=config.enable_reflection,
        max_reflection_attempts=config.max_reflection_attempts,
        knowledge_bases=kb_ids,
        tool_count=len(agent.list_tools()),
        sub_agent_count=len(agent.list_sub_agents()),
    )


class _MissingOverride:
    """Marker meaning "caller did not supply a tenant_override" so the
    single-agent path can do the DB lookup itself, while a batch caller can
    pass an explicit ``None`` (meaning "no override exists") to skip it."""


_OVERRIDE_UNSET = _MissingOverride()


async def _build_agent_info(
    agent,
    agent_id: str,
    *,
    tenant_override: str | None | _MissingOverride = _OVERRIDE_UNSET,
) -> AgentInfo:
    """Build an AgentInfo response from an agent instance.

    ``tenant_override`` lets a batch caller (e.g. list-agents) read the
    full override map once and thread the resolved value (or explicit
    ``None``) per agent — avoiding N+1 DB hits. When omitted, single-agent
    callers (e.g. ``GET /agent/{id}``) get an automatic lookup so the
    response stays consistent with the list endpoint.
    """
    from framework.utils.icon_resolver import IconResolver

    if isinstance(tenant_override, _MissingOverride):
        tenant_override = await get_agent_display_name_override(agent.name)

    icon_color = getattr(agent, "icon_color", None) or getattr(agent.config, "icon_color", None)
    icon_metadata = IconResolver.get_icon_metadata(
        icon=agent.icon,
        icon_type=agent.icon_type,
        icon_color=icon_color,
    )
    display_name = await resolve_agent_display_name(
        name=agent.name,
        decorator_label=getattr(agent, "label", None),
        tenant_override=tenant_override,
    )
    return AgentInfo(
        id=agent_id,
        name=agent.name,
        display_name=display_name,
        description=agent.description,
        icon=icon_metadata.get("icon"),
        icon_type=icon_metadata.get("type"),
        icon_url=icon_metadata.get("url"),
        icon_display=icon_metadata.get("display"),
        icon_color=icon_color,
        tool_count=len(agent.list_tools()),
        sub_agent_count=len(agent.list_sub_agents()),
        capabilities={
            "planning": agent.config.enable_planning,
            "reflection": agent.config.enable_reflection,
        },
    )


async def _build_tool_info(tool, agent, agent_id: str) -> ToolInfo:
    """Build a ToolInfo response, honoring per-agent approval overrides."""
    approval_getter = getattr(agent.tool_manager, "get_effective_approval_config", None)
    effective = approval_getter(tool.name) if callable(approval_getter) else getattr(tool, "approval_config", None)
    get_examples = getattr(tool, "get_examples", None)
    examples = get_examples() if callable(get_examples) else []
    if not isinstance(examples, list):
        examples = []
    version = int(getattr(tool, "version", getattr(tool, "revision", 1)) or 1)
    updated_at = getattr(tool, "updated_at", None)
    # ``input_schema_openai`` returns the cached ``_openai_parameters_schema``
    # nested in ``_tool_definition`` (shared via ``ToolManager._tools_cache``).
    # Deepcopy at the API boundary so a downstream mutation of ``parameters``
    # cannot corrupt the tool's cached schema.
    raw_parameters = getattr(tool, "input_schema_openai", None) or {}
    display_name = await resolve_tool_display_name(
        name=tool.name,
        decorator_label=getattr(tool, "label", None),
    )
    return ToolInfo(
        id=tool.id,
        name=tool.name,
        display_name=display_name,
        description=getattr(tool, "description", None) or "",
        parameters=copy.deepcopy(raw_parameters),
        group=getattr(tool, "group", None),
        # SubAgent now initializes ``self.tags = []`` at __init__, but keep
        # the ``or []`` coercion as defense-in-depth — ToolInfo.tags is a
        # required list and Pydantic rejects None, so any future refactor
        # that lets None through would 500 without this guard.
        tags=getattr(tool, "tags", None) or [],
        icon=getattr(tool, "icon", None),
        icon_variant=getattr(tool, "icon_variant", None),
        icon_color=getattr(tool, "icon_color", None),
        animation_type=getattr(tool, "animation_type", None),
        source_type=getattr(tool, "source_type", None),
        show_in_timeline=getattr(tool, "show_in_timeline", True),
        show_in_panel=getattr(tool, "show_in_panel", False),
        examples=examples,
        requires_approval=bool(effective and effective.enabled),
        client_dependencies=list(getattr(tool, "client_dependencies", ()) or []),
        has_credentials=getattr(tool, "credentials", None) is not None,
        agent_id=agent_id,
        agent_name=agent.name,
        revision=version,
        version=version,
        updated_at=updated_at.isoformat() if hasattr(updated_at, "isoformat") else updated_at,
    )


def _require_can_mutate_persisted_tool(tool_data, current_user: Auth0User) -> None:
    """Reject edits to system tools or user tools owned by a different user."""
    if tool_data.is_system_tool:
        raise HTTPException(status_code=403, detail="System tools cannot be modified through this endpoint")
    owner = getattr(tool_data, "created_by_user_id", None)
    if owner and owner != current_user.auth0_user_id:
        raise HTTPException(status_code=403, detail="Not authorized to modify this tool")


async def _require_agent_control_plane_admin(current_user: Auth0User) -> None:
    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required for agent control-plane changes."
    )


async def _get_persisted_tool_for_runtime_tool(runtime_tool):
    """Resolve the persisted tools row for a runtime tool by ID, then name."""
    from framework.services.tool_service import ToolService

    persisted = await ToolService.get_tool(runtime_tool.id)
    if persisted is None:
        persisted = await ToolService.get_tool_by_name(runtime_tool.name)
    return persisted


async def _apply_agent_config_updates(
    agent_id: str,
    config_update: AgentConfigUpdate,
) -> AgentConfigResponse:
    """
    Apply config updates to an agent and return the updated response.

    Shared logic for PATCH and PUT agent config endpoints.
    """
    db = await get_database()

    updates = config_update.model_dump(exclude_none=True)
    updates["updated_at"] = utc_now_naive()

    # Handle knowledge_bases via agent_knowledge_bases junction table (not an agents column)
    new_kb_ids: list[str] | None = updates.pop("knowledge_bases", None)
    if new_kb_ids is not None:
        try:
            new_kb_ids = await validate_knowledge_base_ids(db, new_kb_ids)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    if "icon_color" in updates:
        icon_color = updates.pop("icon_color")
        existing_agent = await db.get_agent(agent_id)
        current_metadata = dict(existing_agent.metadata) if existing_agent and existing_agent.metadata else {}
        current_metadata["icon_color"] = icon_color
        updates["metadata"] = current_metadata

    updated = await db.update_agent(agent_id, updates)

    if not updated:
        raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

    if new_kb_ids is not None:
        await reconcile_agent_knowledge_bases(db, agent_id, new_kb_ids)

    registry = get_agent_registry()
    await registry.invalidate_cache(agent_id)

    agent = await get_agent_by_id(agent_id)
    kb_ids = await db.get_knowledge_bases(agent_id)

    return _build_agent_config_response(agent, kb_ids)


# =============================================================================
# AGENT MANAGEMENT
# =============================================================================


@router.get("/{id}", response_model=AgentInfo)
async def get_agent_info(
    id: str = Path(..., description="The agent ID"), current_user: Auth0User = Depends(get_current_user)
):
    """Get basic information about an agent."""
    try:
        agent = await get_agent_by_id(id)
        return await _build_agent_info(agent, id)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting agent info: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.delete("/{id}")
async def remove_agent(
    id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Delete an agent from the database.

    This will permanently remove the agent and invalidate any cached instances.
    System agents (MainAgent, MeetingsAgent, etc.) are protected
    and cannot be deleted.
    """
    try:
        await _require_agent_control_plane_admin(current_user)
        db = await get_database()
        agent = await db.get_agent(id)
        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent with ID '{id}' not found")

        if getattr(agent, "implementation_type", "system") == "system":
            raise HTTPException(
                status_code=403, detail=f"Cannot delete system agent '{id}'. System agents are protected."
            )

        success = await db.delete_agent(id)

        if not success:
            raise HTTPException(status_code=500, detail=f"Failed to delete agent '{id}'")

        registry = get_agent_registry()
        await registry.invalidate_cache(id)

        logger.info(f"Deleted agent: {agent.name} ({id})")

        return {"message": f"Agent '{agent.name}' deleted successfully", "agent_id": id}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting agent: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.get("/{id}/config", response_model=AgentConfigResponse)
async def get_agent_config(
    id: str,
    current_user: Auth0User = Depends(get_current_user),  # noqa: ARG001 — router auth plus explicit schema
) -> AgentConfigResponse:
    """Get complete agent configuration."""
    db = await get_database()
    agent, kb_ids = await asyncio.gather(
        get_agent_by_id(id),
        db.get_knowledge_bases(id),
    )
    return _build_agent_config_response(agent, kb_ids)


@router.patch("/{id}/config", response_model=AgentConfigResponse)
async def patch_agent_config(
    config_update: AgentConfigUpdate,
    id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
) -> AgentConfigResponse:
    """
    Update main agent configuration (partial update, authenticated).

    Allows updating system prompt, LLM settings, and knowledge base assignments.
    Requires authentication.
    """
    try:
        await _require_agent_control_plane_admin(current_user)
        return await _apply_agent_config_updates(id, config_update)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating agent config: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


# =============================================================================
# TOOL MANAGEMENT
# =============================================================================


@router.get("/{id}/tools", response_model=list[ToolInfo])
async def list_tools(
    id: str = Path(..., description="The agent ID"), current_user: Auth0User = Depends(get_current_user)
):
    """List all tools available to an agent.

    For MainAgent: Returns all centrally registered tools from the global tool registry.
    For other agents: Returns tools specifically registered to that agent.
    """
    try:
        agent = await get_agent_by_id(id)
        return [await _build_tool_info(tool, agent, id) for tool in agent.tool_manager.list_tools(format="objects")]
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing tools for agent {id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.get("/{id}/tools/{tool_identifier}", response_model=ToolInfo)
async def get_tool_info(
    id: str = Path(..., description="The agent ID"),
    tool_identifier: str = Path(..., description="The tool ID"),
):
    """Get detailed information about a specific tool."""
    try:
        agent = await get_agent_by_id(id)
        tool = _get_tool_by_identifier(agent, tool_identifier)

        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")

        return await _build_tool_info(tool, agent, id)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting tool info: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


class ToolApprovalUpdate(BaseModel):
    enabled: bool
    timeout_seconds: int = Field(300, ge=30, le=3600)


@router.put("/{id}/tools/{tool_identifier}/approval")
async def update_tool_approval(
    id: str,
    tool_identifier: str,
    update: ToolApprovalUpdate,
    current_user: Auth0User = Depends(get_current_user),
):
    try:
        await _require_agent_control_plane_admin(current_user)
        require_tool_scope(current_user, "tools:approve-config")
        agent = await get_agent_by_id(id)
        tool = _get_tool_by_identifier(agent, tool_identifier)
        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")

        agent_id = _resolve_agent_db_id(agent, id)
        db = await get_database()
        persisted = await db.update_agent_tool_config(
            agent_id,
            tool.name,
            {
                "require_approval": update.enabled,
                "approval_timeout": update.timeout_seconds,
            },
        )
        if not persisted:
            logger.warning(
                f"No agent_tools row for agent={agent_id} tool={tool.name}; "
                "approval override is in-memory only until tool is assigned in DB"
            )

        override = ApprovalConfig(enabled=True, timeout_seconds=update.timeout_seconds) if update.enabled else None
        agent.tool_manager.set_approval_override(tool.name, override)

        registry = get_agent_registry()
        await registry.invalidate_cache(agent_id)

        effective = agent.tool_manager.get_effective_approval_config(tool.name)
        return {
            "success": True,
            "requires_approval": bool(effective and effective.enabled),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to update tool approval: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


# =============================================================================
# TOOL REGISTRATION
# =============================================================================


@router.post("/{id}/tools")
async def register_tool(
    request: ToolRegistrationRequest,
    id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Create and register a new tool with an agent.

    Tool will be saved to database and survive server restarts.
    """
    try:
        await _require_agent_control_plane_admin(current_user)
        require_tool_scope(current_user, "tools:write")
        from framework.services.tool_service import ToolService, tool_runtime_from_data
        from framework.tools.secure_executor import SecureExecutor

        # Async `function_code` only runs under the WASM sandbox; the
        # RestrictedPython fallback returns a cryptic "requires WASM sandbox"
        # error at first invocation. Reject at registration time so the
        # operator sees the environment mismatch immediately, not on the
        # first user request.
        if request.function_code and SecureExecutor._code_defines_async_function(request.function_code):
            executor = SecureExecutor()
            if not executor._use_wasm:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "Async function_code tools require the WASM sandbox, which is not "
                        "available in this environment. Either install `wasm_exec` and "
                        "restart the server, or rewrite the tool as a synchronous function."
                    ),
                )
        # ``is not True`` mirrors the update path (line 923). Pydantic typing
        # rejects ``null`` today, but matching guards keeps a future widening
        # to ``bool | None`` from silently re-opening the bypass.
        if request.secure_execution is not True:
            raise HTTPException(status_code=422, detail="Custom tools must use secure_execution=true")

        # Create tool in database first (with persistence). The ``tools.name``
        # column has a unique index (``idx_tools_name_unique``), so duplicate
        # names raise ``IntegrityError`` at commit time. Surface that as a
        # 409 instead of letting the generic 500 handler eat it — callers
        # need to know the conflict is on the name, not a server failure.
        try:
            tool_data = await ToolService.create_tool(
                agent_id=id,
                user_id=current_user.auth0_user_id,
                name=request.name,
                description=request.description,
                function_code=request.function_code,
                parameters=request.parameters,
                tags=request.tags,
                group=request.group,
                icon=request.icon,
                icon_type=request.icon_type,
                icon_color=request.icon_color,
                icon_variant=request.icon_variant,
                animation_type=request.animation_type,
                source_type=request.source_type,
                show_in_timeline=request.show_in_timeline,
                show_in_panel=request.show_in_panel,
                args_schema=request.args_schema,
                param_descriptions=request.param_descriptions,
                secure_execution=True,
                execution_timeout=request.execution_timeout,
                llm_usage=request.llm_usage,
                credentials=request.credentials,
                client_dependencies=request.client_dependencies,
                require_approval=request.require_approval,
                evictable=request.evictable,
            )
        except IntegrityError as exc:
            raise HTTPException(
                status_code=409,
                detail=f"A tool named '{request.name}' already exists in this tenant",
            ) from exc

        # Assign tool to agent via junction table (required for DB persistence)
        db = await get_database()
        await db.assign_tool_to_agent(id, request.name)

        # Now register tool instance with agent for runtime use
        agent = await get_agent_by_id(id)

        # Build runtime Tool from the persisted row so all create paths
        # (this endpoint + tenant lazy-load) produce identical instances.
        tool = tool_runtime_from_data(tool_data)

        # Register with agent (runtime)
        agent.register_tool(tool)

        # Optionally register with additional targets
        if request.target_agent_ids:
            registry = get_agent_registry()
            # Load all target agents concurrently
            agent_results = await asyncio.gather(
                *(registry.get_agent_by_id(tid) for tid in request.target_agent_ids),
                return_exceptions=True,
            )
            target_agents = []
            for target_id, result in zip(request.target_agent_ids, agent_results, strict=True):
                if isinstance(result, Exception):
                    logger.warning(f"Failed to load target agent '{target_id}' during tool registration: {result}")
                elif result and result is not agent:
                    target_agents.append((target_id, result))
            for target_id, target_agent in target_agents:
                try:
                    await db.assign_tool_to_agent(target_id, request.name)
                    if (
                        target_agent.tool_manager.get_tool_by_id(tool.id) is None
                        and target_agent.tool_manager.get_tool(tool.name) is None
                    ):
                        target_agent.register_tool(tool)
                except (RuntimeError, OSError) as e:
                    logger.warning(f"Failed to register tool '{request.name}' with target agent '{target_id}': {e}")

        if request.target_sub_agent_id:
            # Attach to a specific sub-agent under this agent
            sub_agent = await get_sub_agent_by_id(agent, request.target_sub_agent_id)
            if sub_agent:
                # Also assign in junction table for persistence
                await db.assign_tool_to_agent(request.target_sub_agent_id, request.name)
                sub_agent.register_tool(tool)

        # Invalidate tenant tool state so next agent creation picks up new assignments
        tool_registry.invalidate_tenant_state()

        logger.info(f"Registered tool '{request.name}' with agent '{id}' (persisted to DB)")
        return {
            "message": f"Tool '{request.name}' registered successfully with agent '{id}'",
            "tool_id": tool.id,
            "persisted_tool_id": tool_data.id,
            "persisted": True,
            "tool": (await _build_tool_info(tool, agent, id)).model_dump(mode="json"),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error registering tool: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


# -----------------------------------------------------------------------------
# Tool Generation via LLM
# -----------------------------------------------------------------------------


def _build_args_schema_from_code(code_str: str) -> dict:
    """Parse a Python function and return a JSON Schema dict for its parameters."""
    try:
        tree = ast.parse(code_str)
        func = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                func = node
                break
        if not func:
            return {}
        properties = {}
        required = []

        def map_type(ann: str) -> str:
            t = ann.lower()
            if t in {"int", "float"}:
                return "number"
            if t in {"str", "path", "text"}:
                return "string"
            if t in {"bool", "boolean"}:
                return "boolean"
            if t in {"list", "tuple", "set", "sequence"}:
                return "array"
            if t in {"dict", "mapping"}:
                return "object"
            return "string"

        for arg in func.args.args:
            if arg.arg in ("self", "cls"):
                continue
            has_default = False
            if func.args.defaults:
                arg_index = func.args.args.index(arg)
                defaults_start = len(func.args.args) - len(func.args.defaults)
                if arg_index >= defaults_start:
                    has_default = True
            ann = ""
            try:
                if arg.annotation is not None:
                    ann = ast.unparse(arg.annotation)  # type: ignore
            except (ValueError, TypeError):
                ann = ""
            json_type = map_type(ann) if ann else "string"
            properties[arg.arg] = {"type": json_type}
            if not has_default:
                required.append(arg.arg)
        schema = {"type": "object", "properties": properties}
        if required:
            schema["required"] = required
        return schema
    except (SyntaxError, ValueError, TypeError):
        return {}


@router.post("/{id}/tools/generate")
async def generate_tool_code(
    request: ToolGenerationRequest,
    id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Generate Python function code for a tool using the configured LLM service."""
    try:
        await _require_agent_control_plane_admin(current_user)
        require_tool_scope(current_user, "tools:write")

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
        approval_hint = "\nThis tool requires user approval before execution." if request.require_approval else ""
        inputs_hint = f"\nInputs (JSON): {request.inputs}" if request.inputs else ""
        output_hint = (
            f"\nOutput structure (JSON Schema): {request.output_structure}" if request.output_structure else ""
        )
        style_requirements = (
            "\nRequirements: single Python function, robust docstring, explicit type hints, "
            "no external network calls, pure function body."
        )
        prompt = (
            "You are a senior engineer generating a Python tool function.\n"
            f"Specification:\n{spec}{name_hint}{desc_hint}{approval_hint}{inputs_hint}{output_hint}{style_requirements}\n"
            "Return ONLY the Python code for a single function."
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
            tenant_id=current_user.tenant_name,
            model_use_case="code_generation",
            allow_model_policy_fallback=request.model is None,
        )
        # Robust content extraction across providers/shapes
        content = None
        try:
            if hasattr(response, "choices"):
                choice0 = response.choices[0]
                if hasattr(choice0, "message") and hasattr(choice0.message, "content"):
                    content = choice0.message.content
                elif hasattr(choice0, "delta") and hasattr(choice0.delta, "content"):
                    content = choice0.delta.content
            elif isinstance(response, dict):
                choices = response.get("choices") or []
                if choices:
                    msg = choices[0].get("message") or {}
                    content = msg.get("content")
        except (AttributeError, IndexError, KeyError, TypeError):
            content = None
        if content is None and isinstance(response, str):
            content = response
        if not content:
            raise HTTPException(
                status_code=502,
                detail={
                    "error_type": "LLM_EMPTY_RESPONSE",
                    "message": "Tool generation model returned empty content.",
                },
            )

        # Extract first fenced code block if present; else return content
        code_text = content
        if "```" in code_text:
            segments = code_text.split("```")
            extracted = None
            for i in range(1, len(segments)):
                seg = segments[i].strip()
                if not seg:
                    continue
                if "\n" in seg:
                    first_line, rest = seg.split("\n", 1)
                    if first_line.lower().startswith("python") or first_line.lower() in {"py", "python3"}:
                        extracted = rest
                    else:
                        extracted = seg
                else:
                    extracted = seg
                if extracted:
                    break
            code_text = (extracted or "").strip()
        else:
            code_text = code_text.strip()

        if not code_text:
            raise HTTPException(
                status_code=502,
                detail={
                    "error_type": "LLM_EMPTY_CODE",
                    "message": "Tool generation model did not return executable code.",
                },
            )

        args_schema = _build_args_schema_from_code(code_text)

        return {
            "function_code": code_text,
            "name": request.name,
            "description": request.description,
            "require_approval": request.require_approval,
            "icon": request.icon,
            "tags": request.tags or [],
            "group": request.group,
            "args_schema": args_schema,
        }
    except HTTPException:
        raise
    except ToolValidationError as e:
        raise HTTPException(status_code=422, detail=_tool_error_http_detail(e)) from e
    except ToolExecutionError as e:
        raise HTTPException(status_code=502, detail=_tool_error_http_detail(e)) from e
    except ToolError as e:
        raise HTTPException(status_code=400, detail=_tool_error_http_detail(e)) from e
    except Exception as e:
        logger.error(f"Error generating tool code: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


# -----------------------------------------------------------------------------
# Tool Dry-run (Sandbox Execution)
# -----------------------------------------------------------------------------


@router.post("/{id}/tools/dry-run")
async def dry_run_tool(
    request: ToolDryRunRequest,
    id: str = Path(..., description="The agent ID"),  # noqa: ARG001 — route grouping only
    current_user: Auth0User = Depends(get_current_user),
):
    """Execute provided tool code in a sandbox with arguments and return results (no registration)."""
    try:
        await _require_agent_control_plane_admin(current_user)
        require_tool_scope(current_user, "tools:write")
        # Build a temporary Tool instance with secure execution enabled
        from framework.tools.tool import Tool

        exec_timeout = request.execution_timeout if request.execution_timeout is not None else 10.0
        tool = Tool(
            name="_dry_run_tool",
            description="Temporary tool for dry-run",
            function_code=request.function_code,
            secure_execution=True,
            execution_timeout=exec_timeout,
            args_schema=request.args_schema if request.args_schema else None,
        )

        # Validate and execute via the secure path
        # We call the internal secure execution directly using the Tool's API
        # Prepare a minimal execution context through the public run interface
        # However, for dry-run we avoid streaming and call the secure executor path
        validated_args = request.arguments or {}
        # Execute securely
        result = await tool._execute_securely(validated_args, context=None)  # type: ignore
        return {"success": True, "result": result}
    except ToolValidationError as e:
        raise HTTPException(status_code=422, detail=_tool_error_http_detail(e)) from e
    except ToolExecutionError as e:
        raise HTTPException(status_code=400, detail=_tool_error_http_detail(e)) from e
    except ToolError as e:
        raise HTTPException(status_code=400, detail=_tool_error_http_detail(e)) from e
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error during tool dry-run: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.patch("/{id}/tools/{tool_identifier}", response_model=ToolInfo)
async def update_tool(
    request: ToolUpdateRequest,
    id: str = Path(..., description="The agent ID"),
    tool_identifier: str = Path(..., description="The tool ID or name"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Update a persistent user-created tool and increment its revision."""
    try:
        await _require_agent_control_plane_admin(current_user)
        require_tool_scope(current_user, "tools:write")

        from framework.services.tool_service import ToolService, tool_runtime_from_data

        agent = await get_agent_by_id(id)
        runtime_tool = _get_tool_by_identifier(agent, tool_identifier)
        if not runtime_tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")

        persisted = await _get_persisted_tool_for_runtime_tool(runtime_tool)
        if persisted is None:
            raise HTTPException(status_code=404, detail=f"Persistent tool '{tool_identifier}' not found")
        _require_can_mutate_persisted_tool(persisted, current_user)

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
            "llm_usage",
            "credentials",
            "client_dependencies",
        }
        configuration_patch = {key: update_data[key] for key in config_keys if key in update_data}
        if not description_provided and not function_code_provided and not configuration_patch:
            raise HTTPException(status_code=422, detail="No supported tool update fields were provided")

        try:
            from framework.services.tool_service import _UNSET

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
        except RuntimeError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e

        if updated_tool_data is None:
            raise HTTPException(status_code=404, detail=f"Persistent tool '{tool_identifier}' not found")

        updated_tool = tool_runtime_from_data(updated_tool_data)
        agent.tool_manager.remove_tool(runtime_tool.name)
        agent.register_tool(updated_tool)

        tool_registry.invalidate_tenant_state()
        with contextlib.suppress(Exception):
            await get_agent_registry().invalidate_cache(id)

        return await _build_tool_info(updated_tool, agent, id)
    except HTTPException:
        raise
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Error updating tool: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


# -----------------------------------------------------------------------------
# Tool Persistence (Optional - writes a decorated tool file)
# -----------------------------------------------------------------------------


@router.post("/{id}/tools/persist")
async def persist_tool(
    request: ToolPersistenceRequest,
    id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Persist tool code to tools/user/ as a decorated module for auto-discovery on restart."""
    try:
        await _require_agent_control_plane_admin(current_user)
        require_tool_scope(current_user, "tools:write")
        if not _is_non_production_environment():
            raise HTTPException(
                status_code=403,
                detail="Persisting tool source files is disabled outside non-production environments",
            )

        path = _resolve_user_tool_path(request)
        _ensure_user_tool_package(path.parent)

        code = request.function_code.strip()
        ast.parse(code)

        decorator_lines = [
            "from framework.decorators import tool",
            "",
            (
                f"@tool(name={request.name!r}, description={request.description!r},"
                f" icon={request.icon or ''!r}, icon_color={request.icon_color or ''!r},"
                f" require_approval={request.require_approval!r})"
            ),
        ]
        contents = "\n".join(decorator_lines) + "\n" + code + "\n"
        with open(path, "w", encoding="utf-8") as f:
            f.write(contents)
        return {"message": "Tool persisted", "path": str(path)}
    except SyntaxError as e:
        raise HTTPException(status_code=422, detail=f"function_code is not valid Python: {e.msg}") from e
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error persisting tool: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.delete("/{id}/tools/{tool_identifier}", response_model=MessageResponse)
async def unregister_tool(
    id: str = Path(..., description="The agent ID"),
    tool_identifier: str = Path(..., description="The tool ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Unregister a tool from an agent."""
    try:
        await _require_agent_control_plane_admin(current_user)
        require_tool_scope(current_user, "tools:write")
        agent = await get_agent_by_id(id)

        # Get the tool first to find its name for removal
        tool = _get_tool_by_identifier(agent, tool_identifier)
        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
        if tool_registry.is_capability_tool(tool.name):
            raise HTTPException(status_code=403, detail="Capability tools are controlled by agent configuration")

        persisted = await _get_persisted_tool_for_runtime_tool(tool)
        if persisted is not None and not persisted.is_system_tool:
            _require_can_mutate_persisted_tool(persisted, current_user)

        db = await get_database()
        await db.unassign_tool_from_agent(id, tool.name)
        # The user-visible operation is "remove this tool from this agent".
        # Drop it from the runtime tool manager *before* the opportunistic
        # global-row cleanup so a transient `delete_tool` failure (DB blip,
        # advisory-lock contention) doesn't leave the agent's runtime in a
        # state that disagrees with the now-committed unassignment.
        success = agent.tool_manager.remove_tool(tool.name)
        if persisted is not None and not persisted.is_system_tool:
            from framework.services.tool_service import ToolService

            if await ToolService.count_active_assignments(tool.name) == 0:
                # Best-effort: an orphaned persisted row with zero assignments
                # is a low-risk cleanup target; failure here doesn't undo the
                # user-visible unassignment, just logs and moves on.
                try:
                    await ToolService.delete_tool(persisted.id)
                except Exception as cleanup_error:  # noqa: BLE001
                    logger.warning(
                        f"Tool '{tool.name}' fully unassigned but persisted-row "
                        f"delete failed; leaving as orphan for later cleanup: "
                        f"{cleanup_error}"
                    )

        if success:
            # Invalidate tenant tool state so next agent creation picks up the removal
            tool_registry.invalidate_tenant_state()
            with contextlib.suppress(Exception):
                await get_agent_registry().invalidate_cache(id)
            return MessageResponse(message=f"Tool '{tool.name}' unregistered successfully from agent '{id}'")
        else:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error unregistering tool: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e
