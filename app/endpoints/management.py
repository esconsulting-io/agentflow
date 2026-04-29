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
from pathlib import Path as FilesystemPath
import re

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field

from app.endpoints.shared import (
    AgentConfigResponse,
    AgentConfigUpdate,
    MessageResponse,
    ToolDryRunRequest,
    ToolGenerationRequest,
    ToolInfo,
    ToolPersistenceRequest,
    ToolRegistrationRequest,
    config_to_dict,
    get_agent_by_id,
    get_agent_registry,
    get_sub_agent_by_id,
    logger,
)
from app.middleware.auth0_middleware import Auth0User, get_current_user
from config.settings import NON_PRODUCTION_ENVIRONMENTS, settings
from framework.database.connection import get_database
from framework.exceptions import ToolError, ToolExecutionError, ToolValidationError
from framework.models.agent_models import AgentInfo
from framework.models.approval_models import ApprovalConfig
from framework.registry import tool_registry
from framework.services import ServiceRegistry
from framework.services.knowledge_base_assignments import (
    reconcile_agent_knowledge_bases,
    validate_knowledge_base_ids,
)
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
        "message": error.message,
        "tool_name": error.tool_name,
        "retryable": error.is_retryable,
        "details": error.details or {},
        "inputs": error.inputs or {},
        "execution_id": error.execution_id,
    }


def _get_tool_by_identifier(agent, tool_identifier: str):
    """Look up a tool by ID first, then by name."""
    return agent.tool_manager.get_tool_by_id(tool_identifier) or agent.tool_manager.get_tool(tool_identifier)


def _is_non_production_environment() -> bool:
    """Return true for local/test/staging environments where source persistence is allowed."""
    return settings.ENVIRONMENT.lower() in NON_PRODUCTION_ENVIRONMENTS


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
    return AgentConfigResponse(
        name=agent.name,
        description=agent.description,
        icon=agent.icon,
        llm_config=config_to_dict(config.llm_config),
        system_prompt=agent.system_prompt,
        custom_instructions=config.custom_instructions,
        additional_context=config.additional_context,
        max_turns=config.max_turns,
        enable_planning=config.enable_planning,
        enable_retrieval=config.enable_retrieval,
        enable_reflection=config.enable_reflection,
        max_reflection_attempts=config.max_reflection_attempts,
        knowledge_bases=kb_ids,
        tool_count=len(agent.list_tools()),
        sub_agent_count=len(agent.list_sub_agents()),
    )


def _build_agent_info(agent, agent_id: str) -> AgentInfo:
    """Build an AgentInfo response from an agent instance."""
    from framework.utils.icon_resolver import IconResolver

    icon_metadata = IconResolver.get_icon_metadata(
        icon=agent.icon,
        icon_type=agent.icon_type,
    )
    return AgentInfo(
        id=agent_id,
        name=agent.name,
        label=agent.label,
        description=agent.description,
        icon=icon_metadata.get("icon"),
        icon_type=icon_metadata.get("type"),
        icon_url=icon_metadata.get("url"),
        icon_display=icon_metadata.get("display"),
        tool_count=len(agent.list_tools()),
        sub_agent_count=len(agent.list_sub_agents()),
        capabilities={
            "planning": agent.config.enable_planning,
            "retrieval": agent.config.enable_retrieval,
            "reflection": agent.config.enable_reflection,
        },
    )


def _build_tool_info(tool, agent, agent_id: str) -> ToolInfo:
    """Build a ToolInfo response, honoring per-agent approval overrides."""
    effective = agent.tool_manager.get_effective_approval_config(tool.name)
    get_examples = getattr(tool, "get_examples", None)
    examples = get_examples() if callable(get_examples) else []
    if not isinstance(examples, list):
        examples = []
    return ToolInfo(
        id=tool.id,
        name=tool.name,
        label=tool.label,
        description=tool.description or "",
        parameters=tool.input_schema_openai,
        group=tool.group,
        # SubAgent now initializes ``self.tags = []`` at __init__, but keep
        # the ``or []`` coercion as defense-in-depth — ToolInfo.tags is a
        # required list and Pydantic rejects None, so any future refactor
        # that lets None through would 500 without this guard.
        tags=getattr(tool, "tags", None) or [],
        icon=tool.icon,
        icon_variant=tool.icon_variant,
        icon_color=tool.icon_color,
        animation_type=tool.animation_type,
        examples=examples,
        requires_approval=bool(effective and effective.enabled),
        agent_id=agent_id,
        agent_name=agent.name,
    )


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
        return _build_agent_info(agent, id)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting agent info: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.get("/", response_model=list[AgentInfo])
async def list_agents(current_user: Auth0User = Depends(get_current_user)):
    """List all registered agents."""
    try:
        registry = get_agent_registry()
        agent_configs = await registry.list_active_agents(include_system_agents=True)
        loaded_agents = await asyncio.gather(
            *(registry.get_agent_by_id(cfg.id, use_cache=True) for cfg in agent_configs),
            return_exceptions=True,
        )
        agents_info = [
            _build_agent_info(agent, cfg.id)
            for cfg, agent in zip(agent_configs, loaded_agents, strict=False)
            if not isinstance(agent, Exception) and agent is not None
        ]
        logger.info(f"Returning {len(agents_info)} agents via /agents endpoint")
        return agents_info
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing agents: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.delete("/{id}")
async def remove_agent(id: str = Path(..., description="The agent ID")):
    """
    Delete an agent from the database.

    This will permanently remove the agent and invalidate any cached instances.
    System agents (MainAgent, MeetingsAgent, etc.) are protected
    and cannot be deleted.
    """
    try:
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
async def get_agent_config(id: str) -> AgentConfigResponse:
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
        return [_build_tool_info(tool, agent, id) for tool in agent.tool_manager.list_tools(format="objects")]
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

        return _build_tool_info(tool, agent, id)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting tool info: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e


class ToolApprovalUpdate(BaseModel):
    enabled: bool
    timeout_seconds: int = Field(300, ge=30, le=3600)


@router.put("/{id}/tools/{tool_identifier}/approval")
async def update_tool_approval(id: str, tool_identifier: str, update: ToolApprovalUpdate):
    try:
        agent = await get_agent_by_id(id)
        tool = _get_tool_by_identifier(agent, tool_identifier)
        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")

        agent_id = getattr(agent, "_db_agent_id", None) or id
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
        from framework.models.approval_models import ApprovalConfig
        from framework.services.tool_service import ToolService
        from framework.tools.tool import Tool

        # Create tool in database first (with persistence)
        tool_data = await ToolService.create_tool(
            agent_id=id,
            user_id=current_user.auth0_user_id,
            name=request.name,
            description=request.description,
            function_code=request.function_code,
            tags=request.tags,
            group=request.group,
            icon=request.icon,
            icon_type=request.icon_type,
            icon_color=request.icon_color,
            icon_variant=request.icon_variant,
            args_schema=request.args_schema,
            param_descriptions=request.param_descriptions,
            secure_execution=request.secure_execution,
            execution_timeout=request.execution_timeout,
            llm_usage=request.llm_usage,
            credentials=request.credentials,
            require_approval=request.require_approval,
        )

        # Assign tool to agent via junction table (required for DB persistence)
        db = await get_database()
        await db.assign_tool_to_agent(id, request.name)

        # Now register tool instance with agent for runtime use
        agent = await get_agent_by_id(id)

        approval_cfg = ApprovalConfig(enabled=True) if request.require_approval else None
        tool_kwargs = {}
        if request.args_schema is not None:
            tool_kwargs["args_schema"] = request.args_schema
        if request.param_descriptions is not None:
            tool_kwargs["param_descriptions"] = request.param_descriptions
        if request.execution_timeout is not None:
            tool_kwargs["execution_timeout"] = request.execution_timeout

        tool = Tool(
            name=request.name,
            description=request.description,
            function_code=request.function_code,
            tags=request.tags,
            group=request.group,
            icon=request.icon,
            icon_type=request.icon_type,
            icon_color=request.icon_color,
            icon_variant=request.icon_variant,
            secure_execution=request.secure_execution,
            approval_config=approval_cfg,
            **tool_kwargs,
        )
        # Keep runtime tool ID aligned with the persisted DB tool_id so
        # /tools/{tool_id} and deletion by tool_id work deterministically.
        tool._id = tool_data.id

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
                    logger.warning(
                        "Failed to load target agent '%s' during tool registration: %s",
                        target_id,
                        result,
                    )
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
                    logger.warning(
                        "Failed to register tool '%s' with target agent '%s': %s",
                        request.name,
                        target_id,
                        e,
                    )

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
            if isinstance(node, ast.FunctionDef):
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
async def dry_run_tool(request: ToolDryRunRequest, id: str = Path(..., description="The agent ID")):
    """Execute provided tool code in a sandbox with arguments and return results (no registration)."""
    try:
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


# -----------------------------------------------------------------------------
# Tool Persistence (Optional - writes a decorated tool file)
# -----------------------------------------------------------------------------


@router.post("/{id}/tools/persist")
async def persist_tool(
    request: ToolPersistenceRequest,
    id: str = Path(..., description="The agent ID"),
):
    """Persist tool code to tools/user/ as a decorated module for auto-discovery on restart."""
    try:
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
):
    """Unregister a tool from an agent."""
    try:
        agent = await get_agent_by_id(id)

        # Get the tool first to find its name for removal
        tool = _get_tool_by_identifier(agent, tool_identifier)
        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")

        # Remove tool from agent using its name (internal storage key)
        success = agent.tool_manager.remove_tool(tool.name)

        if success:
            # Invalidate tenant tool state so next agent creation picks up the removal
            tool_registry.invalidate_tenant_state()
            return MessageResponse(message=f"Tool '{tool.name}' unregistered successfully from agent '{id}'")
        else:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error unregistering tool: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal error") from e
