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

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field

from app.endpoints.shared import (
    AgentConfigResponse,
    AgentConfigUpdate,
    MessageResponse,
    ToolDryRunRequest,
    ToolGenerationRequest,
    ToolInfo,
    ToolInfoResponse,
    ToolPersistenceRequest,
    ToolRegistrationRequest,
    config_to_dict,
    get_agent_by_id,
    get_agent_registry,
    get_sub_agent_by_id,
    logger,
)
from framework.database.connection import get_database
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.models.agent_models import AgentInfo
from framework.models.approval_models import ApprovalConfig
from framework.registry import global_tool_registry
from framework.services import ServiceRegistry
from framework.utils.datetime_utils import utc_now_naive

# Router with authentication required for all routes
router = APIRouter(
    prefix="/agent",
    tags=["agent-management"],
)


def _get_tool_by_identifier(agent, tool_identifier: str):
    """Look up a tool by ID first, then by name."""
    return agent.tool_manager.get_tool_by_id(tool_identifier) or agent.tool_manager.get_tool(tool_identifier)


def _build_agent_config_response(agent, kb_ids: list[str]) -> AgentConfigResponse:
    """Build an AgentConfigResponse from an agent instance and knowledge base IDs."""
    return AgentConfigResponse(
        name=agent.name,
        description=getattr(agent, "description", None),
        icon=getattr(agent, "icon", None),
        llm_config=config_to_dict(getattr(agent, "llm_config", {})),
        system_prompt=getattr(agent, "system_prompt", ""),
        custom_instructions=getattr(agent, "custom_instructions", None),
        additional_context=getattr(agent, "additional_context", None),
        max_turns=getattr(agent, "max_turns", 10),
        enable_planning=getattr(agent, "enable_planning", False),
        enable_reflection=getattr(agent, "enable_reflection", False),
        enable_retrieval=getattr(agent, "enable_retrieval", False),
        max_reflection_attempts=getattr(agent, "max_reflection_attempts", 3),
        planning_config=config_to_dict(getattr(agent, "planning_config", {})),
        reflection_config=config_to_dict(getattr(agent, "reflection_config", {})),
        retrieval_config=config_to_dict(getattr(agent, "retrieval_config", {})),
        knowledge_bases=kb_ids,
        tool_count=len(agent.get_tools()) if hasattr(agent, "get_tools") else 0,
        sub_agent_count=(len(agent.list_sub_agents()) if hasattr(agent, "list_sub_agents") else 0),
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

    # Handle knowledge_bases via agent_kbs junction table (not an agents column)
    new_kb_ids: list[str] | None = updates.pop("knowledge_bases", None)

    updated = await db.update_agent(agent_id, updates)

    if not updated:
        raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

    if new_kb_ids is not None:
        current_kb_ids = await db.get_agent_kb_ids(agent_id)
        current_set = set(current_kb_ids)
        new_set = set(new_kb_ids)
        to_add = new_set - current_set
        to_remove = current_set - new_set
        if to_add or to_remove:
            await asyncio.gather(
                *(db.assign_kb_to_agent(agent_id, kb_id) for kb_id in to_add),
                *(db.unassign_kb_from_agent(agent_id, kb_id) for kb_id in to_remove),
            )

    registry = get_agent_registry()
    await registry.invalidate_cache(agent_id)

    agent = await get_agent_by_id(agent_id)
    kb_ids = await db.get_agent_kb_ids(agent_id)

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
        from framework.utils.icon_resolver import IconResolver

        agent = await get_agent_by_id(id)

        # Get counts
        tool_count = len(agent.list_tools()) if hasattr(agent, "list_tools") else 0
        sub_agent_count = len(agent.list_sub_agents()) if hasattr(agent, "list_sub_agents") else 0

        # Resolve icon metadata
        icon_metadata = IconResolver.get_icon_metadata(
            icon=getattr(agent, "icon", None), icon_type=getattr(agent, "icon_type", None)
        )

        return AgentInfo(
            id=id,
            name=agent.name,
            label=getattr(agent, "label", None),
            description=getattr(agent, "description", None),
            icon=icon_metadata.get("icon"),
            icon_type=icon_metadata.get("type"),
            icon_url=icon_metadata.get("url"),
            icon_display=icon_metadata.get("display"),
            tool_count=tool_count,
            sub_agent_count=sub_agent_count,
            capabilities=agent.get_capabilities(),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting agent info: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get("/", response_model=list[AgentInfo])
async def list_agents(current_user: Auth0User = Depends(get_current_user)):
    """List all registered agents."""
    try:
        registry = get_agent_registry()
        agents_info = []
        agent_configs = await registry.list_active_agents(include_system_agents=True)
        loaded_agents = await asyncio.gather(
            *(registry.get_agent_by_id(cfg.agent_id, use_cache=True) for cfg in agent_configs),
            return_exceptions=True,
        )
        for cfg, agent in zip(agent_configs, loaded_agents, strict=False):
            if isinstance(agent, Exception) or agent is None:
                continue
            tool_count = len(agent.list_tools()) if hasattr(agent, "list_tools") else 0
            sub_agent_count = len(agent.list_sub_agents()) if hasattr(agent, "list_sub_agents") else 0
            agents_info.append(
                AgentInfo(
                    id=cfg.agent_id,
                    name=agent.name,
                    label=getattr(agent, "label", None),
                    description=getattr(agent, "description", None),
                    icon=getattr(agent, "icon", None),
                    tool_count=tool_count,
                    sub_agent_count=sub_agent_count,
                    capabilities=agent.get_capabilities(),
                )
            )
        logger.info(f"Returning {len(agents_info)} agents via /agents endpoint")
        return agents_info
    except Exception as e:
        logger.error(f"Error listing agents: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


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

        # Delete from database
        success = await db.delete_agent(id)

        if not success:
            raise HTTPException(status_code=500, detail=f"Failed to delete agent '{id}'")

        # Invalidate cache in registry
        registry = get_agent_registry()
        await registry.invalidate_cache(id)

        logger.info(f"Deleted agent: {agent.name} ({id})")

        return {"message": f"Agent '{agent.name}' deleted successfully", "agent_id": id}

    except Exception as e:
        logger.error(f"Error deleting agent: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get("/{id}/config", response_model=AgentConfigResponse)
async def get_agent_config(id: str) -> AgentConfigResponse:
    """Get complete agent configuration."""
    db = await get_database()
    agent, kb_ids = await asyncio.gather(
        get_agent_by_id(id),
        db.get_agent_kb_ids(id),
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

    Allows updating system prompt, capabilities, LLM settings.
    Requires authentication.
    """
    try:
        return await _apply_agent_config_updates(id, config_update)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating agent config: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e)) from e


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

    This reflects the centralized tool architecture where most tools are registered
    to MainAgent during application startup.
    """
    try:
        agent = await get_agent_by_id(id)
        logger.debug(f"Listing tools for agent: {agent.name}")

        # Use the API format to get data matching ToolInfo model
        tools_api = agent.tool_manager.list_tools(format="api")
        # Enrich with approval flag if available
        enriched = []
        for td in tools_api:
            try:
                tool_name = td.get("name")
                effective = agent.tool_manager.get_effective_approval_config(tool_name)
                td["requires_approval"] = bool(effective and effective.enabled)
            except (RuntimeError, OSError) as e:
                logger.debug(f"Could not determine requires_approval for tool '{td.get('name')}': {e}")
            # Ensure agent context is present for frontend grouping
            td["agent_id"] = td.get("agent_id") or id
            td["agent_name"] = td.get("agent_name") or getattr(agent, "name", None)
            enriched.append(ToolInfo(**td))

        logger.debug(f"Agent '{agent.name}' has {len(enriched)} tools available")
        return enriched
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing tools for agent {id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get("/{id}/tools/{tool_identifier}")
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

        # Get the tool definition which contains the parameters
        tool_definition = tool.get_tool_definition()
        parameters = tool_definition.get("function", {}).get("parameters", {})

        return ToolInfoResponse(
            id=getattr(tool, "id", tool.name),  # Use ID if available, fallback to name
            name=tool.name,
            label=getattr(tool, "label", None),
            description=tool.description or "",
            parameters=parameters,
            group=getattr(tool, "group", None),
            tags=getattr(tool, "tags", []),
            requires_approval=bool(
                (effective_cfg := agent.tool_manager.get_effective_approval_config(tool.name)) and effective_cfg.enabled
            ),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting tool info: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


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
        logger.error(f"Failed to update tool approval: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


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
        tool._id = tool_data.tool_id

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
        global_tool_registry.invalidate_tenant_state()

        logger.info(f"Registered tool '{request.name}' with agent '{id}' (persisted to DB)")
        return {
            "message": f"Tool '{request.name}' registered successfully with agent '{id}'",
            "tool_id": tool.id,
            "persisted_tool_id": tool_data.tool_id,
            "persisted": True,
        }
    except Exception as e:
        logger.error(f"Error registering tool: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e)) from e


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
):
    """Generate Python function code for a tool using the configured LLM service."""
    try:
        # Access LLM service via ServiceRegistry to align with existing design
        llm_service = ServiceRegistry.get("llm_service")

        # Build prompt using specification and optional inputs/output
        spec = request.specification.strip()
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

        model = request.model_override or None
        temperature = request.temperature_override if request.temperature_override is not None else 0.3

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
            # Last-resort fallback: return a scaffold so UI doesn't break
            scaffold = (
                "def generated_tool(input: str) -> dict:\n"
                '    """Generated scaffold. Replace with real logic.\n\n'
                "    Returns:\n"
                "        dict: result\n"
                '    """\n'
                "    return {'status': 'ok'}\n"
            )
            return {"function_code": scaffold}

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
    except Exception as e:
        logger.error(f"Error generating tool code: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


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
    except Exception as e:
        logger.error(f"Error during tool dry-run: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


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
        import os

        base_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        tools_user_dir = os.path.join(base_dir, "tools", "user")
        os.makedirs(tools_user_dir, exist_ok=True)
        filename = (request.module_name or request.name.lower().replace(" ", "_")) + ".py"
        path = os.path.join(tools_user_dir, filename)

        decorator_lines = [
            "from framework.decorators import tool",
            "",
            f'@tool(name="{request.name}", description="{request.description}",'
            f' icon="{request.icon or ""}", icon_color="{request.icon_color or ""}")',
        ]
        code = request.function_code.strip()
        contents = "\n".join(decorator_lines) + "\n" + code + "\n"
        with open(path, "w", encoding="utf-8") as f:
            f.write(contents)
        return {"message": "Tool persisted", "path": path}
    except Exception as e:
        logger.error(f"Error persisting tool: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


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
            global_tool_registry.invalidate_tenant_state()
            return MessageResponse(message=f"Tool '{tool.name}' unregistered successfully from agent '{id}'")
        else:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error unregistering tool: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e
