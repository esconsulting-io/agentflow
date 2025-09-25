"""
Agent Management Endpoints.

This module contains endpoints for managing agents, tools, and sub-agents:
- GET agent info, config, and listings
- POST to register tools and sub-agents
- DELETE to remove tools and sub-agents
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Path
from pydantic import BaseModel

from framework.agents.sub_agent import SubAgent
from framework.models.agent_models import (
    AgentInfo,
    SubAgentInfo,
    SubAgentInfoResponse,
)
from framework.models.approval_models import ApprovalConfig

from app.endpoints.shared import (
    AgentConfigResponse,
    AgentConfigUpdate,  # Added for config updates
    SubAgentConfigResponse,
    SubAgentConfigUpdate,
    SubAgentRegistrationRequest,
    SubAgentToolRegistrationRequest,
    ToolDryRunRequest,
    ToolGenerationRequest,
    ToolInfo,
    ToolInfoResponse,
    ToolPersistenceRequest,
    ToolRegistrationRequest,
    get_agent_by_id,
    get_agent_registry,
    logger,
)

# Create router
router = APIRouter(prefix="/agent", tags=["agent-management"])

# =============================================================================
# AGENT MANAGEMENT
# =============================================================================


@router.get("/{agent_id}", response_model=AgentInfo)
async def get_agent_info(agent_id: str = Path(..., description="The agent ID")):
    """Get basic information about an agent."""
    try:
        agent = get_agent_by_id(agent_id)

        # Get counts
        tool_count = len(agent.list_tools()) if hasattr(agent, "list_tools") else 0
        sub_agent_count = (
            len(agent.list_sub_agents()) if hasattr(agent, "list_sub_agents") else 0
        )

        # Get capabilities from agent config
        capabilities = {
            "retrieval": getattr(agent.config, "enable_retrieval", False),
            "planning": getattr(agent.config, "enable_planning", False),
            "reasoning": getattr(agent.config, "enable_reasoning", False),
            "reflection": getattr(agent.config, "enable_reflection", False),
        }

        return AgentInfo(
            id=agent_id,  # Use the agent_id from the URL path
            name=agent.name,
            description=getattr(agent, "description", None),
            icon=getattr(agent, "icon", None),
            tool_count=tool_count,
            sub_agent_count=sub_agent_count,
            capabilities=capabilities,
        )
    except HTTPException:
        # Re-raise HTTPExceptions (like 404) without wrapping
        raise
    except Exception as e:
        logger.error(f"Error getting agent info: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/", response_model=list[AgentInfo])
async def list_agents():
    """List all registered agents."""
    try:
        registry = get_agent_registry()
        agents_info = []
        for agent_id, agent in registry.list_all():
            tool_count = len(agent.list_tools()) if hasattr(agent, "list_tools") else 0
            sub_agent_count = (
                len(agent.list_sub_agents()) if hasattr(agent, "list_sub_agents") else 0
            )
            capabilities = {
                "retrieval": getattr(agent.config, "enable_retrieval", False),
                "planning": getattr(agent.config, "enable_planning", False),
                "reasoning": getattr(agent.config, "enable_reasoning", False),
                "reflection": getattr(agent.config, "enable_reflection", False),
            }
            agents_info.append(
                AgentInfo(
                    id=agent_id,
                    name=agent.name,
                    description=getattr(agent, "description", None),
                    icon=getattr(agent, "icon", None),
                    tool_count=tool_count,
                    sub_agent_count=sub_agent_count,
                    capabilities=capabilities,
                )
            )
        return agents_info
    except Exception as e:
        logger.error(f"Error listing agents: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{agent_id}")
async def remove_agent(agent_id: str = Path(..., description="The agent ID")):
    """Remove an agent from the registry."""
    try:
        from .shared import get_agent_registry

        registry = get_agent_registry()

        if not registry.get_by_id(agent_id):
            raise HTTPException(
                status_code=404, detail=f"Agent with ID '{agent_id}' not found"
            )

        registry.remove(agent_id)
        return {"message": f"Agent '{agent_id}' removed successfully"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error removing agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{agent_id}/config", response_model=AgentConfigResponse)
async def get_agent_config(agent_id: str) -> AgentConfigResponse:
    """Get complete agent configuration."""
    agent = get_agent_by_id(agent_id)

    def config_to_dict(config_obj):
        """Convert config object to dict, handling both dict and object types."""
        if isinstance(config_obj, dict):
            return config_obj
        elif hasattr(config_obj, "__dict__"):
            return {
                k: v for k, v in config_obj.__dict__.items() if not k.startswith("_")
            }
        else:
            return {}

    return AgentConfigResponse(
        name=agent.name,
        description=getattr(agent, "description", None),
        icon=getattr(agent, "icon", None),
        llm_config=config_to_dict(getattr(agent, "llm_config", {})),
        system_prompt=getattr(agent, "system_prompt", ""),
        custom_instructions=getattr(agent, "custom_instructions", None),
        additional_context=getattr(agent, "additional_context", None),
        examples=getattr(agent, "examples", None),
        max_turns=getattr(agent, "max_turns", 10),
        enable_planning=getattr(agent, "enable_planning", False),
        enable_reasoning=getattr(agent, "enable_reasoning", False),
        enable_reflection=getattr(agent, "enable_reflection", False),
        enable_retrieval=getattr(agent, "enable_retrieval", False),
        max_reflection_attempts=getattr(agent, "max_reflection_attempts", 3),
        planning_config=config_to_dict(getattr(agent, "planning_config", {})),
        reasoning_config=config_to_dict(getattr(agent, "reasoning_config", {})),
        reflection_config=config_to_dict(getattr(agent, "reflection_config", {})),
        retrieval_config=config_to_dict(getattr(agent, "retrieval_config", {})),
        knowledge_bases=getattr(agent, "knowledge_bases", None),
        tool_count=len(agent.get_tools()) if hasattr(agent, "get_tools") else 0,
        sub_agent_count=(
            len(agent.get_sub_agents()) if hasattr(agent, "get_sub_agents") else 0
        ),
    )


@router.put("/{agent_id}/config", response_model=AgentConfigResponse)
async def update_agent_config(
    config_update: AgentConfigUpdate,
    agent_id: str = Path(..., description="The agent ID"),
) -> AgentConfigResponse:
    """Update agent configuration at runtime."""
    agent = get_agent_by_id(agent_id)

    def config_to_dict(config_obj):
        """Convert config object to dict, handling both dict and object types."""
        if isinstance(config_obj, dict):
            return config_obj
        elif hasattr(config_obj, "__dict__"):
            return {
                k: v for k, v in config_obj.__dict__.items() if not k.startswith("_")
            }
        else:
            return {}

    # Update agent configuration dynamically
    try:
        # Update LLM config if provided
        if config_update.llm_config is not None:
            if hasattr(agent, "config") and hasattr(agent.config, "llm_config"):
                # Merge with existing config to preserve other settings
                existing_llm_config = config_to_dict(agent.config.llm_config)
                existing_llm_config.update(config_update.llm_config)
                agent.config.llm_config = existing_llm_config
                logger.info(
                    f"Updated LLM config for agent '{agent.name}': {config_update.llm_config}"
                )

        # Update other config fields if provided
        if config_update.system_prompt is not None:
            agent.config.system_prompt = config_update.system_prompt

        if config_update.custom_instructions is not None:
            agent.config.custom_instructions = config_update.custom_instructions

        if config_update.additional_context is not None:
            agent.config.additional_context = config_update.additional_context

        if config_update.examples is not None:
            agent.config.examples = config_update.examples

        if config_update.max_turns is not None:
            agent.config.max_turns = config_update.max_turns

        if config_update.enable_planning is not None:
            agent.config.enable_planning = config_update.enable_planning

        if config_update.enable_reasoning is not None:
            agent.config.enable_reasoning = config_update.enable_reasoning

        if config_update.enable_reflection is not None:
            agent.config.enable_reflection = config_update.enable_reflection

        if config_update.enable_retrieval is not None:
            agent.config.enable_retrieval = config_update.enable_retrieval

        if config_update.max_reflection_attempts is not None:
            agent.config.max_reflection_attempts = config_update.max_reflection_attempts

        if config_update.planning_config is not None:
            agent.config.planning_config = config_update.planning_config

        if config_update.reasoning_config is not None:
            agent.config.reasoning_config = config_update.reasoning_config

        if config_update.reflection_config is not None:
            agent.config.reflection_config = config_update.reflection_config

        if config_update.retrieval_config is not None:
            agent.config.retrieval_config = config_update.retrieval_config

        if config_update.knowledge_bases is not None:
            agent.config.knowledge_bases = config_update.knowledge_bases

        logger.info(f"Successfully updated configuration for agent '{agent.name}'")

    except Exception as e:
        logger.error(f"Failed to update agent configuration: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to update agent configuration: {str(e)}"
        )

    # Return updated configuration
    return AgentConfigResponse(
        name=agent.name,
        description=getattr(agent, "description", None),
        icon=getattr(agent, "icon", None),
        llm_config=config_to_dict(getattr(agent, "llm_config", {})),
        system_prompt=getattr(agent, "system_prompt", ""),
        custom_instructions=getattr(agent, "custom_instructions", None),
        additional_context=getattr(agent, "additional_context", None),
        examples=getattr(agent, "examples", None),
        max_turns=getattr(agent, "max_turns", 10),
        enable_planning=getattr(agent, "enable_planning", False),
        enable_reasoning=getattr(agent, "enable_reasoning", False),
        enable_reflection=getattr(agent, "enable_reflection", False),
        enable_retrieval=getattr(agent, "enable_retrieval", False),
        max_reflection_attempts=getattr(agent, "max_reflection_attempts", 3),
        planning_config=config_to_dict(getattr(agent, "planning_config", {})),
        reasoning_config=config_to_dict(getattr(agent, "reasoning_config", {})),
        reflection_config=config_to_dict(getattr(agent, "reflection_config", {})),
        retrieval_config=config_to_dict(getattr(agent, "retrieval_config", {})),
        knowledge_bases=getattr(agent, "knowledge_bases", None),
        tool_count=len(agent.get_tools()) if hasattr(agent, "get_tools") else 0,
        sub_agent_count=(
            len(agent.get_sub_agents()) if hasattr(agent, "get_sub_agents") else 0
        ),
    )


# =============================================================================
# TOOL MANAGEMENT
# =============================================================================


@router.get("/{agent_id}/tools", response_model=list[ToolInfo])
async def list_tools(agent_id: str = Path(..., description="The agent ID")):
    """List all tools available to an agent.

    For MasterAgent: Returns all centrally registered tools from the global tool registry.
    For other agents: Returns tools specifically registered to that agent.

    This reflects the centralized tool architecture where most tools are registered
    to MasterAgent during application startup.
    """
    try:
        agent = get_agent_by_id(agent_id)
        logger.debug(f"Listing tools for agent: {agent.name}")

        # Use the API format to get data matching ToolInfo model
        tools_api = agent.tool_manager.list_tools(format="api")
        # Enrich with approval flag if available
        enriched = []
        for td in tools_api:
            try:
                tool_obj = agent.tool_manager.get_tool(td.get("name"))
                if tool_obj and hasattr(tool_obj, "requires_approval"):
                    td["requires_approval"] = bool(tool_obj.requires_approval())
            except Exception:
                pass
            # Ensure agent context is present for frontend grouping
            td["agent_id"] = td.get("agent_id") or agent_id
            td["agent_name"] = td.get("agent_name") or getattr(agent, "name", None)
            enriched.append(ToolInfo(**td))

        logger.debug(f"Agent '{agent.name}' has {len(enriched)} tools available")
        return enriched
    except HTTPException:
        # Re-raise HTTPExceptions (like 404) without wrapping
        raise
    except Exception as e:
        logger.error(f"Error listing tools for agent {agent_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{agent_id}/tools/{tool_identifier}")
async def get_tool_info(
    agent_id: str = Path(..., description="The agent ID"),
    tool_identifier: str = Path(..., description="The tool ID or name"),
):
    """Get detailed information about a specific tool."""
    try:
        agent = get_agent_by_id(agent_id)

        # Get the tool object using either ID or name
        tool = agent.tool_manager.get_tool_by_identifier(tool_identifier)

        if not tool:
            raise HTTPException(
                status_code=404, detail=f"Tool '{tool_identifier}' not found"
            )

        # Get the tool definition which contains the parameters
        tool_definition = tool.get_tool_definition()
        parameters = tool_definition.get("function", {}).get("parameters", {})

        return ToolInfoResponse(
            id=getattr(tool, "id", tool.name),  # Use ID if available, fallback to name
            name=tool.name,
            description=tool.description or "",
            parameters=parameters,
            group=getattr(tool, "group", None),
            tags=getattr(tool, "tags", []),
            examples=tool.get_examples(),
            requires_approval=(
                bool(tool.requires_approval())
                if hasattr(tool, "requires_approval")
                else None
            ),
        )
    except HTTPException:
        # Re-raise HTTPExceptions (like 404) without wrapping
        raise
    except Exception as e:
        logger.error(f"Error getting tool info: {e}")
        raise HTTPException(status_code=500, detail=str(e))


class ToolApprovalUpdate(BaseModel):
    enabled: bool
    timeout: int = 300


@router.put("/{agent_id}/tools/{tool_identifier}/approval")
async def update_tool_approval(
    agent_id: str, tool_identifier: str, update: ToolApprovalUpdate
):
    try:
        agent = get_agent_by_id(agent_id)
        tool = agent.tool_manager.get_tool_by_identifier(tool_identifier)
        if not tool:
            raise HTTPException(
                status_code=404, detail=f"Tool '{tool_identifier}' not found"
            )
        if update.enabled:
            tool.approval_config = ApprovalConfig(
                enabled=True, timeout=update.timeout or 300
            )
        else:
            tool.approval_config = None
        return {
            "success": True,
            "requires_approval": bool(
                tool.requires_approval and tool.requires_approval()
            ),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to update tool approval: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================================
# SUB-AGENT MANAGEMENT
# =============================================================================


@router.get("/{agent_id}/subagents", response_model=list[SubAgentInfo])
async def list_sub_agents(agent_id: str = Path(..., description="The agent ID")):
    """List all sub-agents available to an agent."""
    try:
        agent = get_agent_by_id(agent_id)

        sub_agents = []
        agent_sub_agents = agent.get_sub_agents()
        for sub_agent in agent_sub_agents:
            # Get tool schema from sub-agent if available
            tool_schema = {}
            if hasattr(sub_agent, "get_tool_definition"):
                try:
                    tool_definition = sub_agent.get_tool_definition()
                    tool_schema = tool_definition.get("function", {}).get(
                        "parameters", {}
                    )
                except Exception:
                    tool_schema = {}

            sub_agents.append(
                SubAgentInfo(
                    id=getattr(
                        sub_agent, "id", sub_agent.name
                    ),  # Fallback to name for backward compatibility
                    name=sub_agent.name,
                    description=getattr(sub_agent, "description", None),
                    icon=getattr(sub_agent, "icon", None),
                    tool_schema=tool_schema,
                )
            )

        return sub_agents
    except HTTPException:
        # Re-raise HTTPExceptions (like 404) without wrapping
        raise
    except Exception as e:
        logger.error(f"Error listing sub-agents: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{agent_id}/subagents/{subagent_id}")
async def get_sub_agent_info(
    agent_id: str = Path(..., description="The agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID"),
):
    """Get detailed information about a specific sub-agent."""
    try:
        agent = get_agent_by_id(agent_id)

        # Find the sub-agent using ID
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)

        if not sub_agent:
            raise HTTPException(
                status_code=404, detail=f"Sub-agent '{subagent_id}' not found"
            )

        # Get tool schema from sub-agent if available
        tool_schema = {}
        if hasattr(sub_agent, "get_tool_definition"):
            try:
                tool_definition = sub_agent.get_tool_definition()
                tool_schema = tool_definition.get("function", {}).get("parameters", {})
            except Exception:
                tool_schema = {}

        return SubAgentInfoResponse(
            id=getattr(
                sub_agent, "id", sub_agent.name
            ),  # Fallback to name for backward compatibility
            name=sub_agent.name,
            description=getattr(sub_agent, "description", None),
            icon=getattr(sub_agent, "icon", None),
            tool_schema=tool_schema,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting sub-agent info: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================================
# TOOL REGISTRATION
# =============================================================================


@router.post("/{agent_id}/tools")
async def register_tool(
    request: ToolRegistrationRequest,
    agent_id: str = Path(..., description="The agent ID"),
):
    """Register a new tool with an agent."""
    try:
        agent = get_agent_by_id(agent_id)

        # Import Tool class
        from framework.models.approval_models import ApprovalConfig
        from framework.tools.tool import Tool

        # Create tool instance
        approval_cfg = (
            ApprovalConfig(enabled=True) if request.require_approval else None
        )
        tool_kwargs = {}
        if request.args_schema is not None:
            tool_kwargs["args_schema"] = request.args_schema
        if request.param_descriptions is not None:
            tool_kwargs["param_descriptions"] = request.param_descriptions
        if request.examples is not None:
            tool_kwargs["examples"] = request.examples
        if request.execution_timeout is not None:
            tool_kwargs["execution_timeout"] = request.execution_timeout
        tool = Tool(
            name=request.name,
            description=request.description,
            function_code=request.function_code,
            tags=request.tags,
            group=request.group,
            icon=request.icon,
            icon_color=request.icon_color,
            secure_execution=request.secure_execution,
            llm_usage=request.llm_usage,
            credentials=request.credentials,
            approval_config=approval_cfg,
            **tool_kwargs,
        )

        # Register with agent
        agent.register_tool(tool)

        # Optionally register with additional targets
        if request.target_agent_ids:
            registry = get_agent_registry()
            for target_id in request.target_agent_ids:
                try:
                    target_agent = registry.get_by_id(target_id)
                    if target_agent and target_agent is not agent:
                        target_agent.register_tool(tool)
                except Exception:
                    continue

        if request.target_sub_agent_id:
            # Attach to a specific sub-agent under this agent
            sub_agent = agent.get_sub_agent_by_identifier(request.target_sub_agent_id)
            if sub_agent:
                sub_agent.register_tool(tool)

        return {
            "message": f"Tool '{request.name}' registered successfully with agent '{agent_id}'"
        }
    except Exception as e:
        logger.error(f"Error registering tool: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# -----------------------------------------------------------------------------
# Tool Generation via LLM
# -----------------------------------------------------------------------------


@router.post("/{agent_id}/tools/generate")
async def generate_tool_code(
    request: ToolGenerationRequest,
    agent_id: str = Path(..., description="The agent ID"),
):
    """Generate Python function code for a tool using the configured LLM service."""
    try:
        # Access LLM service via ServiceRegistry to align with existing design
        from framework.services import ServiceRegistry

        llm_service = ServiceRegistry.get("llm_service")

        # Build prompt using specification and optional inputs/output
        spec = request.specification.strip()
        name_hint = f"\nDesired name: {request.name}" if request.name else ""
        desc_hint = (
            f"\nDesired description: {request.description}"
            if request.description
            else ""
        )
        approval_hint = (
            "\nThis tool requires human approval before execution."
            if request.require_approval
            else ""
        )
        inputs_hint = f"\nInputs (JSON): {request.inputs}" if request.inputs else ""
        output_hint = (
            f"\nOutput structure (JSON Schema): {request.output_structure}"
            if request.output_structure
            else ""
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
        temperature = (
            request.temperature_override
            if request.temperature_override is not None
            else 0.3
        )

        messages = []
        if request.system_prompt:
            messages.append({"role": "system", "content": request.system_prompt})
        messages.append({"role": "user", "content": prompt})

        # Call LLM (non-streaming)
        response = await llm_service.create_chat_completion(
            messages=messages,
            model=model or "openai/gpt-4o",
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
        except Exception:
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
                    if first_line.lower().startswith(
                        "python"
                    ) or first_line.lower() in {"py", "python3"}:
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

        # === Build args_schema from generated code (AI chooses inputs) ===
        def _build_args_schema_from_code(code_str: str) -> dict:
            import ast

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

                # Simple python->JSON schema type mapping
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
                    if arg.arg in ("self", "cls"):  # skip methods
                        continue
                    # Determine default
                    has_default = False
                    # Match defaults by aligning from the end
                    if func.args.defaults:
                        arg_index = func.args.args.index(arg)
                        defaults_start = len(func.args.args) - len(func.args.defaults)
                        if arg_index >= defaults_start:
                            has_default = True
                    # Determine annotation
                    ann = ""
                    try:
                        if arg.annotation is not None:
                            ann = ast.unparse(arg.annotation)  # type: ignore
                    except Exception:
                        ann = ""
                    json_type = map_type(ann) if ann else "string"
                    properties[arg.arg] = {"type": json_type}
                    if not has_default:
                        required.append(arg.arg)
                schema = {"type": "object", "properties": properties}
                if required:
                    schema["required"] = required
                return schema
            except Exception:
                return {}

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
    except Exception as e:
        logger.error(f"Error generating tool code: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# -----------------------------------------------------------------------------
# Tool Dry-run (Sandbox Execution)
# -----------------------------------------------------------------------------


@router.post("/{agent_id}/tools/dry-run")
async def dry_run_tool(
    request: ToolDryRunRequest, agent_id: str = Path(..., description="The agent ID")
):
    """Execute provided tool code in a sandbox with arguments and return results (no registration)."""
    try:
        # Build a temporary Tool instance with secure execution enabled
        from framework.tools.tool import Tool

        exec_timeout = (
            request.execution_timeout if request.execution_timeout is not None else 10.0
        )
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
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error during tool dry-run: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# -----------------------------------------------------------------------------
# Tool Persistence (Optional - writes a decorated tool file)
# -----------------------------------------------------------------------------


@router.post("/{agent_id}/tools/persist")
async def persist_tool(
    request: ToolPersistenceRequest,
    agent_id: str = Path(..., description="The agent ID"),
):
    """Persist tool code to tools/user/ as a decorated module for auto-discovery on restart."""
    try:
        import os

        base_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        tools_user_dir = os.path.join(base_dir, "tools", "user")
        os.makedirs(tools_user_dir, exist_ok=True)
        filename = (
            request.module_name or request.name.lower().replace(" ", "_")
        ) + ".py"
        path = os.path.join(tools_user_dir, filename)

        decorator_lines = [
            "from framework.decorators import tool",
            "",
            f"@tool(name=\"{request.name}\", description=\"{request.description}\", icon=\"{request.icon or ''}\", icon_color=\"{request.icon_color or ''}\")",
        ]
        code = request.function_code.strip()
        contents = "\n".join(decorator_lines) + "\n" + code + "\n"
        with open(path, "w", encoding="utf-8") as f:
            f.write(contents)
        return {"message": "Tool persisted", "path": path}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error persisting tool: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{agent_id}/tools/{tool_identifier}")
async def unregister_tool(
    agent_id: str = Path(..., description="The agent ID"),
    tool_identifier: str = Path(..., description="The tool ID or name"),
):
    """Unregister a tool from an agent."""
    try:
        agent = get_agent_by_id(agent_id)

        # Get the tool first to find its name for removal
        tool = agent.tool_manager.get_tool_by_identifier(tool_identifier)
        if not tool:
            raise HTTPException(
                status_code=404, detail=f"Tool '{tool_identifier}' not found"
            )

        # Remove tool from agent using its name (internal storage key)
        success = agent.tool_manager.remove_tool(tool.name)

        if success:
            return {
                "message": f"Tool '{tool.name}' unregistered successfully from agent '{agent_id}'"
            }
        else:
            raise HTTPException(
                status_code=404, detail=f"Tool '{tool_identifier}' not found"
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error unregistering tool: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================================
# SUB-AGENT DYNAMIC CREATION
# =============================================================================


def create_dynamic_sub_agent(request: SubAgentRegistrationRequest) -> SubAgent:
    """
    Create a SubAgent instance from frontend configuration.

    This function creates a sub-agent on-the-fly based on the configuration
    provided by the frontend, mimicking what the @sub_agent decorator does.

    Args:
        request: SubAgentRegistrationRequest with configuration

    Returns:
        SubAgent instance ready for registration
    """

    # Create dynamic class (mimics @sub_agent decorator behavior)
    class DynamicSubAgent(SubAgent):
        pass

    # Instantiate with all the configuration from frontend
    return DynamicSubAgent(
        name=request.name,
        description=request.description,
        icon=request.icon,
        system_prompt=request.system_prompt,
        llm_config=request.llm_config,
        enable_retrieval=request.enable_retrieval,
        enable_planning=request.enable_planning,
        enable_reasoning=request.enable_reasoning,
        enable_reflection=request.enable_reflection,
    )


# =============================================================================
# SUB-AGENT REGISTRATION
# =============================================================================


@router.post("/{agent_id}/subagents")
async def register_sub_agent(
    request: SubAgentRegistrationRequest,
    agent_id: str = Path(..., description="The agent ID"),
):
    """Register a sub-agent with an agent (registry-based or dynamic creation)."""
    try:
        agent = get_agent_by_id(agent_id)

        # DETECTION LOGIC: llm_config presence indicates dynamic creation
        if request.llm_config:
            # Dynamic creation mode - create sub-agent from frontend config
            sub_agent = create_dynamic_sub_agent(request)
            logger.info(
                f"Created dynamic sub-agent '{request.name}' with config: {request.llm_config}"
            )
        else:
            # Registry lookup mode - existing behavior
            registry = get_agent_registry()
            sub_agent = registry.get_by_name(request.name)
            if not sub_agent:
                raise HTTPException(
                    status_code=404,
                    detail=f"Sub-agent '{request.name}' not found in registry",
                )
            logger.info(f"Retrieved sub-agent '{request.name}' from registry")

        # Common registration path (unchanged)
        agent.register_sub_agent(sub_agent)

        return {
            "message": f"Sub-agent '{request.name}' registered successfully with agent '{agent_id}'"
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error registering sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{agent_id}/subagents/{subagent_id}")
async def unregister_sub_agent(
    agent_id: str = Path(..., description="The agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID"),
):
    """Unregister a sub-agent from an agent."""
    try:
        agent = get_agent_by_id(agent_id)

        # Find the sub-agent first
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
        if not sub_agent:
            raise HTTPException(
                status_code=404, detail=f"Sub-agent '{subagent_id}' not found"
            )

        # Remove sub-agent from agent using its name (internal storage key)
        if sub_agent.name in agent._sub_agents:
            del agent._sub_agents[sub_agent.name]
            return {
                "message": f"Sub-agent '{sub_agent.name}' unregistered successfully from agent '{agent_id}'"
            }
        else:
            raise HTTPException(
                status_code=404, detail=f"Sub-agent '{subagent_id}' not found"
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error unregistering sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{agent_id}/subagents/{subagent_id}/tools", response_model=list[ToolInfo])
async def get_subagent_tools(agent_id: str, subagent_id: str) -> list[ToolInfo]:
    """List only the tools directly registered to a specific sub-agent.

    This excludes any tools registered to the master agent. Use this when you
    need the sub-agent's own toolset.
    """
    try:
        agent = get_agent_by_id(agent_id)
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
        if not sub_agent:
            raise HTTPException(
                status_code=404, detail=f"Sub-agent '{subagent_id}' not found"
            )

        tool_dicts = []
        if hasattr(sub_agent, "tool_manager") and sub_agent.tool_manager:
            tool_dicts = sub_agent.tool_manager.list_tools(format="api")
        return [ToolInfo(**td) for td in tool_dicts]
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error getting tools for sub-agent {subagent_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail=str(e))


# Note: The sub-agent tools endpoint returns only the sub-agent's registered tools.


@router.post("/{agent_id}/subagents/{subagent_id}/tools")
async def register_subagent_tool(
    request: SubAgentToolRegistrationRequest,
    agent_id: str = Path(..., description="The agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID"),
):
    """Register an existing tool with a sub-agent.

    This endpoint registers existing tools (from the master agent) to sub-agents.
    For creating new tools for sub-agents, use the separate tool creation endpoint.
    """
    try:
        agent = get_agent_by_id(agent_id)

        # Find the sub-agent using ID
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)

        if not sub_agent:
            raise HTTPException(
                status_code=404, detail=f"Sub-agent '{subagent_id}' not found"
            )

        # Look up the existing tool from the master agent
        tool = agent.tool_manager.get_tool_by_identifier(request.tool_identifier)

        if not tool:
            raise HTTPException(
                status_code=404,
                detail=f"Tool '{request.tool_identifier}' not found on master agent",
            )

        # Check if tool is already registered to sub-agent
        if sub_agent.tool_manager.has_tool_id(tool.id):
            raise HTTPException(
                status_code=400,
                detail=f"Tool '{tool.name}' is already registered to sub-agent '{subagent_id}'",
            )

        # Register the existing tool instance with sub-agent
        sub_agent.register_tool(tool)

        return {
            "message": f"Tool '{tool.name}' registered successfully with sub-agent '{subagent_id}'"
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error registering tool to sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{agent_id}/subagents/{subagent_id}/tools/create")
async def create_subagent_tool(
    request: ToolRegistrationRequest,
    agent_id: str = Path(..., description="The agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID"),
):
    """Create a new tool and register it with a sub-agent.

    This endpoint creates brand new tools specifically for sub-agents.
    For registering existing tools to sub-agents, use the main tools endpoint.
    """
    try:
        agent = get_agent_by_id(agent_id)

        # Find the sub-agent using ID
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)

        if not sub_agent:
            raise HTTPException(
                status_code=404, detail=f"Sub-agent '{subagent_id}' not found"
            )

        # Import Tool class
        from framework.tools.tool import Tool

        # Create tool instance
        tool = Tool(
            name=request.name,
            description=request.description,
            function_code=request.function_code,
            tags=request.tags,
            group=request.group,
        )

        # Register with sub-agent (SubAgent inherits register_tool from Agent)
        sub_agent.register_tool(tool)

        return {
            "message": f"Tool '{request.name}' created and registered successfully with sub-agent '{subagent_id}'"
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating tool for sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{agent_id}/subagents/{subagent_id}/tools/{tool_identifier}")
async def unregister_subagent_tool(
    agent_id: str = Path(..., description="The agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID"),
    tool_identifier: str = Path(..., description="The tool ID or name"),
):
    """Unregister a tool from a sub-agent."""
    try:
        agent = get_agent_by_id(agent_id)

        # Find the sub-agent using ID
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)

        if not sub_agent:
            raise HTTPException(
                status_code=404, detail=f"Sub-agent '{subagent_id}' not found"
            )

        # Get the tool first to find its name for removal
        tool = sub_agent.tool_manager.get_tool_by_identifier(tool_identifier)
        if not tool:
            raise HTTPException(
                status_code=404,
                detail=f"Tool '{tool_identifier}' not found on sub-agent '{subagent_id}'",
            )

        # Remove tool from sub-agent using its name (internal storage key)
        success = sub_agent.tool_manager.remove_tool(tool.name)

        if success:
            return {
                "message": f"Tool '{tool.name}' unregistered successfully from sub-agent '{subagent_id}'"
            }
        else:
            raise HTTPException(
                status_code=404,
                detail=f"Tool '{tool_identifier}' not found on sub-agent '{subagent_id}'",
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error unregistering tool from sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get(
    "/{agent_id}/subagents/{subagent_id}/config", response_model=SubAgentConfigResponse
)
async def get_subagent_config(
    agent_id: str, subagent_id: str
) -> SubAgentConfigResponse:
    """Get complete sub-agent configuration."""
    agent = get_agent_by_id(agent_id)

    def config_to_dict(config_obj):
        """Convert config object to dict, handling both dict and object types."""
        if isinstance(config_obj, dict):
            return config_obj
        elif hasattr(config_obj, "__dict__"):
            return {
                k: v for k, v in config_obj.__dict__.items() if not k.startswith("_")
            }
        else:
            return {}

    # Find the sub-agent using either ID or name
    sub_agent = agent.get_sub_agent_by_identifier(subagent_id)

    if not sub_agent:
        raise HTTPException(
            status_code=404, detail=f"Sub-agent '{subagent_id}' not found"
        )

    return SubAgentConfigResponse(
        name=sub_agent.name,
        description=getattr(sub_agent, "description", None),
        icon=getattr(sub_agent, "icon", None),
        llm_config=config_to_dict(getattr(sub_agent, "llm_config", {})),
        system_prompt=getattr(sub_agent, "system_prompt", ""),
        custom_instructions=getattr(sub_agent, "custom_instructions", None),
        additional_context=getattr(sub_agent, "additional_context", None),
        examples=getattr(sub_agent, "examples", None),
        max_turns=getattr(sub_agent, "max_turns", 10),
        enable_planning=getattr(sub_agent, "enable_planning", False),
        enable_reasoning=getattr(sub_agent, "enable_reasoning", False),
        enable_reflection=getattr(sub_agent, "enable_reflection", False),
        enable_retrieval=getattr(sub_agent, "enable_retrieval", False),
        max_reflection_attempts=getattr(sub_agent, "max_reflection_attempts", 3),
        planning_config=config_to_dict(getattr(sub_agent, "planning_config", {})),
        reasoning_config=config_to_dict(getattr(sub_agent, "reasoning_config", {})),
        reflection_config=config_to_dict(getattr(sub_agent, "reflection_config", {})),
        retrieval_config=config_to_dict(getattr(sub_agent, "retrieval_config", {})),
        knowledge_bases=getattr(sub_agent, "knowledge_bases", None),
        tool_count=(
            len(sub_agent.tool_manager.list_tools())
            if hasattr(sub_agent, "tool_manager")
            else 0
        ),
        sub_agent_count=0,  # Sub-agents don't have nested sub-agents
    )


@router.put(
    "/{agent_id}/subagents/{subagent_id}/config", response_model=SubAgentConfigResponse
)
async def update_subagent_config(
    config_update: SubAgentConfigUpdate,
    agent_id: str = Path(..., description="The parent agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID"),
) -> SubAgentConfigResponse:
    """Update sub-agent configuration at runtime."""
    agent = get_agent_by_id(agent_id)

    def config_to_dict(config_obj):
        """Convert config object to dict, handling both dict and object types."""
        if isinstance(config_obj, dict):
            return config_obj
        elif hasattr(config_obj, "__dict__"):
            return {
                k: v for k, v in config_obj.__dict__.items() if not k.startswith("_")
            }
        else:
            return {}

    # Find the sub-agent
    sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
    if not sub_agent:
        raise HTTPException(
            status_code=404, detail=f"Sub-agent '{subagent_id}' not found"
        )

    # Update sub-agent configuration dynamically
    try:
        # Update LLM config if provided
        if config_update.llm_config is not None:
            if hasattr(sub_agent, "config") and hasattr(sub_agent.config, "llm_config"):
                # Merge with existing config to preserve other settings
                existing_llm_config = config_to_dict(sub_agent.config.llm_config)
                existing_llm_config.update(config_update.llm_config)
                sub_agent.config.llm_config = existing_llm_config
                logger.info(
                    f"Updated LLM config for sub-agent '{sub_agent.name}': {config_update.llm_config}"
                )

        # Update other config fields if provided
        if config_update.system_prompt is not None:
            sub_agent.config.system_prompt = config_update.system_prompt

        if config_update.custom_instructions is not None:
            sub_agent.config.custom_instructions = config_update.custom_instructions

        if config_update.additional_context is not None:
            sub_agent.config.additional_context = config_update.additional_context

        if config_update.examples is not None:
            sub_agent.config.examples = config_update.examples

        if config_update.max_turns is not None:
            sub_agent.config.max_turns = config_update.max_turns

        if config_update.enable_planning is not None:
            sub_agent.config.enable_planning = config_update.enable_planning

        if config_update.enable_reasoning is not None:
            sub_agent.config.enable_reasoning = config_update.enable_reasoning

        if config_update.enable_reflection is not None:
            sub_agent.config.enable_reflection = config_update.enable_reflection

        if config_update.enable_retrieval is not None:
            sub_agent.config.enable_retrieval = config_update.enable_retrieval

        if config_update.max_reflection_attempts is not None:
            sub_agent.config.max_reflection_attempts = (
                config_update.max_reflection_attempts
            )

        if config_update.planning_config is not None:
            sub_agent.config.planning_config = config_update.planning_config

        if config_update.reasoning_config is not None:
            sub_agent.config.reasoning_config = config_update.reasoning_config

        if config_update.reflection_config is not None:
            sub_agent.config.reflection_config = config_update.reflection_config

        if config_update.retrieval_config is not None:
            sub_agent.config.retrieval_config = config_update.retrieval_config

        if config_update.knowledge_bases is not None:
            sub_agent.config.knowledge_bases = config_update.knowledge_bases

        logger.info(
            f"Successfully updated configuration for sub-agent '{sub_agent.name}'"
        )

    except Exception as e:
        logger.error(f"Failed to update sub-agent configuration: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to update sub-agent configuration: {str(e)}",
        )

    # Return updated configuration
    return SubAgentConfigResponse(
        name=sub_agent.name,
        description=getattr(sub_agent, "description", None),
        icon=getattr(sub_agent, "icon", None),
        llm_config=config_to_dict(getattr(sub_agent, "llm_config", {})),
        system_prompt=getattr(sub_agent, "system_prompt", ""),
        custom_instructions=getattr(sub_agent, "custom_instructions", None),
        additional_context=getattr(sub_agent, "additional_context", None),
        examples=getattr(sub_agent, "examples", None),
        max_turns=getattr(sub_agent, "max_turns", 10),
        enable_planning=getattr(sub_agent, "enable_planning", False),
        enable_reasoning=getattr(sub_agent, "enable_reasoning", False),
        enable_reflection=getattr(sub_agent, "enable_reflection", False),
        enable_retrieval=getattr(sub_agent, "enable_retrieval", False),
        max_reflection_attempts=getattr(sub_agent, "max_reflection_attempts", 3),
        planning_config=config_to_dict(getattr(sub_agent, "planning_config", {})),
        reasoning_config=config_to_dict(getattr(sub_agent, "reasoning_config", {})),
        reflection_config=config_to_dict(getattr(sub_agent, "reflection_config", {})),
        retrieval_config=config_to_dict(getattr(sub_agent, "retrieval_config", {})),
        knowledge_bases=getattr(sub_agent, "knowledge_bases", None),
        tool_count=(
            len(sub_agent.tool_manager.list_tools())
            if hasattr(sub_agent, "tool_manager")
            else 0
        ),
        sub_agent_count=0,  # Sub-agents don't have nested sub-agents
    )


# =============================================================================
# MCP EXPORT (Sub-Agent → MCP Server bundle)
# =============================================================================


class MCPExportOptions(BaseModel):
    include_tools: bool = True
    selected_tool_names: list[str] | None = None
    include_kbs: bool = False
    selected_kb_ids: list[str] | None = None
    kb_backend: str | None = None  # 'faiss' | 'pgvector' | None
    include_services: list[str] = []  # e.g., ['salesforce']
    include_env_values: dict[str, str] | None = None  # optional, may contain API keys
    runtime_mode: str = "standalone"  # 'standalone' (vendored) | 'package'


@router.post("/{agent_id}/subagents/{subagent_id}/export/mcp")
async def export_subagent_as_mcp(
    agent_id: str, subagent_id: str, options: MCPExportOptions
):
    """Export a sub-agent as a downloadable MCP server bundle (zip)."""
    try:
        import io
        import json as _json
        import textwrap
        from zipfile import ZIP_DEFLATED, ZipFile

        agent = get_agent_by_id(agent_id)
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
        if not sub_agent:
            raise HTTPException(
                status_code=404, detail=f"Sub-agent '{subagent_id}' not found"
            )

        # Fetch sub-agent config snapshot
        sub_cfg = await get_subagent_config(
            agent_id, subagent_id
        )  # reuse existing function

        # Collect tools (filter if selected)
        tools_for_export = []
        if options.include_tools:
            try:
                all_tools = await get_subagent_tools(agent_id, subagent_id)
                # Export ALL available tools by default if none specified
                if options.selected_tool_names:
                    name_set = set(options.selected_tool_names)
                    tools_for_export = [t for t in all_tools if t.name in name_set]
                else:
                    tools_for_export = all_tools
            except Exception:
                tools_for_export = []

        # KB metadata and artifacts
        kb_manifest = []
        kb_artifacts: list[tuple[str, bytes]] = []  # (zip_path, data)
        if options.include_kbs:
            try:
                from framework.knowledge.knowledge_base import KnowledgeBase

                # If no selection provided, include ALL registered KBs by default
                kb_ids = (
                    options.selected_kb_ids
                    if options.selected_kb_ids
                    else [kb.id for kb in KnowledgeBase.get_all()]
                )
                for kb_id in kb_ids:
                    kb = KnowledgeBase.get_by_id(kb_id)
                    if not kb:
                        continue
                    stats = kb.get_stats()
                    # Determine embedding metadata (best-effort)
                    embedding_model = None
                    embedding_dimension = None
                    try:
                        # Prefer OpenAI embedder default (dimension depends on model)
                        from framework.knowledge.embedders.openai_embedder import (
                            OpenAIEmbedder,
                        )

                        em = OpenAIEmbedder()
                        embedding_model = em.model
                        embedding_dimension = em.get_embedding_dimension()
                    except Exception:
                        try:
                            from framework.knowledge.embedders.sentence_transformer import (
                                SentenceTransformerEmbedder,
                            )

                            se = SentenceTransformerEmbedder()
                            embedding_model = getattr(
                                se,
                                "model_name",
                                "sentence-transformers/all-MiniLM-L6-v2",
                            )
                            embedding_dimension = 384
                        except Exception:
                            embedding_model = "unknown"
                            embedding_dimension = None

                    kb_manifest.append(
                        {
                            "id": kb.id,
                            "name": kb.name,
                            "description": kb.description,
                            "backend": options.kb_backend
                            or getattr(kb, "vector_db_type", "unknown"),
                            "stats": stats,
                            "embedding_model": embedding_model,
                            "embedding_dimension": embedding_dimension,
                        }
                    )

                    # For FAISS, bundle cached artifacts alongside
                    try:
                        if (
                            options.kb_backend
                            or getattr(kb, "vector_db_type", "").lower()
                        ) == "faiss":
                            base_path = getattr(kb, "cache_path", None)
                            if base_path:
                                import json as _json_local
                                import os as _os
                                import pickle as _pickle

                                faiss_path = f"{base_path}.faiss"
                                pkl_path = f"{base_path}.pkl"
                                # Read if present and add to zip under kb_data/<kb_name>/
                                kb_dir = f"kb_data/{kb.name}"
                                if _os.path.exists(faiss_path):
                                    with open(faiss_path, "rb") as f:
                                        kb_artifacts.append(
                                            (f"{kb_dir}/index.faiss", f.read())
                                        )
                                # Convert doc_map.pkl to doc_map.json for standalone use
                                if _os.path.exists(pkl_path):
                                    try:
                                        with open(pkl_path, "rb") as f:
                                            data = _pickle.load(f)
                                        doc_map = (
                                            data.get("doc_map", {})
                                            if isinstance(data, dict)
                                            else {}
                                        )
                                        # Create a plain JSON serializable mapping: faiss_id -> {id, content, metadata}
                                        plain_doc_map = {}
                                        # Build reverse mapping faiss_id -> document from stored order if available
                                        # The FAISS ids assigned were sequential starting at 0; recover by enumerating
                                        # the stored doc_map keys if present; else iterate values
                                        for faiss_id, doc in doc_map.items():
                                            try:
                                                plain_doc_map[int(faiss_id)] = {
                                                    "id": getattr(doc, "id", None),
                                                    "content": getattr(
                                                        doc, "content", None
                                                    ),
                                                    "metadata": getattr(
                                                        doc, "metadata", {}
                                                    ),
                                                }
                                            except Exception:
                                                continue
                                        kb_artifacts.append(
                                            (
                                                f"{kb_dir}/doc_map.json",
                                                _json_local.dumps(plain_doc_map).encode(
                                                    "utf-8"
                                                ),
                                            )
                                        )
                                    except Exception:
                                        pass
                        # For PGVector, attempt to dump documents+embeddings to JSON
                        elif (
                            options.kb_backend
                            or getattr(kb, "vector_db_type", "").lower()
                        ) == "pgvector":
                            try:
                                from framework.knowledge.vectordb.pgvector_db import (
                                    PGVectorDB as _PGV,
                                )

                                vdb = _PGV(kb_id=kb.id)
                                await vdb._ensure_pool()
                                async with vdb._pool.acquire() as conn:  # type: ignore
                                    rows = await conn.fetch(
                                        "SELECT id, kb_id, content, metadata::text AS metadata_text, embedding::text AS embedding_text FROM kb_documents WHERE kb_id = $1",
                                        kb.id,
                                    )
                                docs = []
                                for r in rows:
                                    md_text = r.get("metadata_text")
                                    try:
                                        md = _json.loads(md_text) if md_text else {}
                                    except Exception:
                                        md = {}
                                    emb_text = r.get("embedding_text") or "[]"
                                    # Try JSON parse; fallback to manual
                                    try:
                                        embedding = _json.loads(emb_text)
                                        if not isinstance(embedding, list):
                                            raise ValueError("bad emb")
                                    except Exception:
                                        try:
                                            emb_str = emb_text.strip().strip("[]")
                                            embedding = [
                                                float(x.strip())
                                                for x in emb_str.split(",")
                                                if x.strip()
                                            ]
                                        except Exception:
                                            embedding = []
                                    docs.append(
                                        {
                                            "id": r.get("id"),
                                            "kb_id": r.get("kb_id"),
                                            "content": r.get("content"),
                                            "metadata": md,
                                            "embedding": embedding,
                                        }
                                    )
                                # Write one file per KB
                                kb_json = _json.dumps(docs, ensure_ascii=False).encode(
                                    "utf-8"
                                )
                                kb_artifacts.append(
                                    (f"data/pgvector/{kb.name}.json", kb_json)
                                )
                            except Exception:
                                # Non-fatal if DB not reachable; skip dump
                                pass
                    except Exception:
                        # Non-fatal: continue without artifacts
                        pass
            except Exception:
                kb_manifest = []

        # Build zip in-memory
        buf = io.BytesIO()
        with ZipFile(buf, mode="w", compression=ZIP_DEFLATED) as zf:
            # README
            readme = f"""
            # MCP Server for Sub-Agent: {sub_cfg.name}

            Quickstart:
            1) Create virtualenv and install dependencies:
               python3 -m venv .venv && source .venv/bin/activate
               pip install -r requirements.txt

            2) Copy .env.sample to .env and set API keys as needed.

            3) Run server:
               python mcp_server.py

            4) In Claude Desktop, add a custom MCP server pointing to this command.

            Notes:
            - KB backend: {options.kb_backend or 'none'}
            - Services: {', '.join(options.include_services) or 'none'}
            """.strip()
            zf.writestr("README.md", readme + "\n")

            # requirements.txt (minimal baseline; extend as we grow)
            reqs = textwrap.dedent(
                """
            python-dotenv>=1.0.0
            openai>=1.30.0
            # If using MCP Python SDK, add the correct package when available.
            # mcp-server (placeholder)
            """
            )
            # Add vendor-specific deps if selected
            if options.include_services:
                # Example: Salesforce client deps placeholder
                if any(
                    s.lower().startswith("salesforce") for s in options.include_services
                ):
                    reqs += "\nsimple-salesforce>=1.12.6\n"
            # Vector backends
            if options.kb_backend == "faiss":
                reqs += "\nfaiss-cpu>=1.7.4\n"
            elif options.kb_backend == "pgvector":
                reqs += "\npsycopg2-binary>=2.9.9\n"
            zf.writestr("requirements.txt", reqs)

            # .env.sample
            sample_env_lines = [
                "# Copy to .env and fill in values",
                "OPENAI_API_KEY=",
                "ANTHROPIC_API_KEY=",
            ]
            # PGVector variables
            if (options.kb_backend or "").lower() == "pgvector":
                sample_env_lines += [
                    "PG_HOST=localhost",
                    "PG_PORT=5432",
                    "PG_USER=postgres",
                    "PG_PASSWORD=postgres",
                    "PG_DATABASE=agent_kb",
                    "# Alternatively provide a full DSN:",
                    "# PG_DSN=postgresql://postgres:postgres@localhost:5432/agent_kb",
                ]
            # Service-specific keys
            if any(
                s.lower().startswith("salesforce") for s in options.include_services
            ):
                sample_env_lines += [
                    "SALESFORCE_USERNAME=",
                    "SALESFORCE_PASSWORD=",
                    "SALESFORCE_SECURITY_TOKEN=",
                    "SALESFORCE_DOMAIN=login",
                ]
            zf.writestr(".env.sample", "\n".join(sample_env_lines) + "\n")

            # Optional .env with provided values (if any requested)
            if options.include_env_values:
                env_lines = [f"{k}={v}" for k, v in options.include_env_values.items()]
                zf.writestr(".env", "\n".join(env_lines) + "\n")

            # docker-compose for pgvector
            if options.kb_backend == "pgvector":
                compose = textwrap.dedent(
                    """
                version: '3.8'
                services:
                  pgvector:
                    image: ankane/pgvector
                    environment:
                      - POSTGRES_USER=postgres
                      - POSTGRES_PASSWORD=postgres
                      - POSTGRES_DB=agent_kb
                    ports:
                      - "5432:5432"
                    volumes:
                      - pgvector_data:/var/lib/postgresql/data
                volumes:
                  pgvector_data:
                """
                )
                zf.writestr("docker-compose.yml", compose)
                # SQL bootstrap
                pg_sql = textwrap.dedent(
                    """
                CREATE EXTENSION IF NOT EXISTS vector;
                CREATE TABLE IF NOT EXISTS kb_documents (
                    id TEXT PRIMARY KEY,
                    kb_id TEXT,
                    content TEXT,
                    metadata JSONB,
                    embedding VECTOR(1536)
                );
                CREATE INDEX IF NOT EXISTS idx_kb_documents_kb ON kb_documents(kb_id);
                CREATE INDEX IF NOT EXISTS idx_kb_documents_meta ON kb_documents USING GIN (metadata);
                CREATE INDEX IF NOT EXISTS idx_kb_documents_emb_ivf ON kb_documents USING ivfflat (embedding vector_cosine_ops) WITH (lists = 100);
                """
                )
                zf.writestr("sql/init.sql", pg_sql)
                # Import loader script
                import_loader = textwrap.dedent(
                    '''
                import os
                import json
                import psycopg2

                def get_dsn():
                    dsn = os.getenv('PG_DSN')
                    if dsn:
                        return dsn
                    host = os.getenv('PG_HOST', 'localhost')
                    port = os.getenv('PG_PORT', '5432')
                    user = os.getenv('PG_USER', 'postgres')
                    password = os.getenv('PG_PASSWORD', '')
                    database = os.getenv('PG_DATABASE', 'postgres')
                    return f"host={host} port={port} user={user} password={password} dbname={database}"

                def main():
                    root = os.path.join(os.getcwd(), 'data', 'pgvector')
                    if not os.path.isdir(root):
                        print('No data to import.')
                        return
                    dsn = get_dsn()
                    conn = psycopg2.connect(dsn)
                    try:
                        cur = conn.cursor()
                        for fname in os.listdir(root):
                            if not fname.endswith('.json'):
                                continue
                            path = os.path.join(root, fname)
                            with open(path, 'r', encoding='utf-8') as f:
                                docs = json.load(f) or []
                            for doc in docs:
                                doc_id = doc.get('id')
                                kb_id = doc.get('kb_id', '')
                                content = doc.get('content', '')
                                md = json.dumps(doc.get('metadata', {}))
                                emb = '[' + ', '.join(str(float(x)) for x in (doc.get('embedding') or [])) + ']'
                                cur.execute(
                                    """
                                    INSERT INTO kb_documents (id, kb_id, content, metadata, embedding)
                                    VALUES (%s, %s, %s, %s::jsonb, %s::vector)
                                    ON CONFLICT (id) DO UPDATE SET
                                        kb_id = EXCLUDED.kb_id,
                                        content = EXCLUDED.content,
                                        metadata = EXCLUDED.metadata,
                                        embedding = EXCLUDED.embedding
                                    """,
                                    (doc_id, kb_id, content, md, emb)
                                )
                            print(f"Imported {len(docs)} docs from {fname}")
                        conn.commit()
                        print('Import complete')
                    finally:
                        conn.close()

                if __name__ == '__main__':
                    main()
                '''
                )
                zf.writestr("scripts/import_pgvector.py", import_loader)

            # Sub-agent manifest
            zf.writestr(
                "config/sub_agent.json", _json.dumps(sub_cfg.model_dump(), indent=2)
            )

            # KB manifest
            if kb_manifest:
                zf.writestr("config/kbs.json", _json.dumps(kb_manifest, indent=2))
                # Write bundled FAISS artifacts if any
                for rel_path, data in kb_artifacts:
                    zf.writestr(rel_path, data)

            # Tools manifest + handlers for code-backed tools
            if tools_for_export:
                tools_serialized = []
                tool_modules_written = set()
                for t in tools_for_export:
                    # Include basic schema if available on ToolInfo
                    params = (
                        getattr(t, "parameters", None)
                        if hasattr(t, "parameters")
                        else None
                    )
                    try:
                        # Some ToolInfo may expose as dict
                        if not params and isinstance(t, dict):
                            params = t.get("parameters")
                    except Exception:
                        params = None
                    t_name = t.name if not isinstance(t, dict) else t.get("name")
                    tools_serialized.append(
                        {
                            "id": (
                                getattr(t, "id", None)
                                if not isinstance(t, dict)
                                else t.get("id")
                            ),
                            "name": t_name,
                            "description": (
                                t.description
                                if not isinstance(t, dict)
                                else t.get("description")
                            ),
                            "group": (
                                getattr(t, "group", None)
                                if not isinstance(t, dict)
                                else t.get("group")
                            ),
                            "tags": (
                                getattr(t, "tags", None)
                                if not isinstance(t, dict)
                                else t.get("tags")
                            ),
                            "parameters": params,
                        }
                    )
                    # Attempt to write handler if function_code available on Tool object
                    try:
                        tool_obj = None
                        # Lookup by name on sub_agent first, then master agent
                        if t_name:
                            tool_obj = sub_agent.tool_manager.get_tool(t_name)
                            if not tool_obj:
                                tool_obj = agent.tool_manager.get_tool(t_name)
                        function_code = (
                            getattr(tool_obj, "function_code", None)
                            if tool_obj
                            else None
                        )
                        if function_code and t_name:
                            # Sanitize module name
                            safe_name = "".join(
                                [
                                    c if (c.isalnum() or c == "_") else "_"
                                    for c in t_name
                                ]
                            )
                            if safe_name not in tool_modules_written:
                                zf.writestr(
                                    f"handlers/tools/{safe_name}.py",
                                    (
                                        function_code
                                        if function_code.endswith("\n")
                                        else function_code + "\n"
                                    ),
                                )
                                tool_modules_written.add(safe_name)
                    except Exception:
                        # Non-fatal; skip code export
                        pass
                zf.writestr(
                    "config/tools.json", _json.dumps(tools_serialized, indent=2)
                )

            # Minimal MCP server entrypoint (placeholder, to be expanded)
            server_py = textwrap.dedent(
                """
            import os
            import sys
            import json
            import math
            from typing import List, Dict, Any
            from dotenv import load_dotenv

            # Optional dependencies
            try:
                import faiss  # type: ignore
            except Exception:
                faiss = None
            try:
                import psycopg2  # type: ignore
            except Exception:
                psycopg2 = None

            # OpenAI client
            try:
                from openai import OpenAI
            except Exception:
                OpenAI = None

            def load_config() -> Dict[str, Any]:
                with open(os.path.join('config', 'sub_agent.json'), 'r', encoding='utf-8') as f:
                    return json.load(f)

            def _load_tools_manifest() -> List[Dict[str, Any]]:
                p = os.path.join('config', 'tools.json')
                if not os.path.exists(p):
                    return []
                try:
                    with open(p, 'r', encoding='utf-8') as f:
                        return json.load(f) or []
                except Exception:
                    return []

            def list_tools(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
                tools: List[Dict[str, Any]] = []
                # Sub-agent primary tool
                name = cfg.get('name', 'SubAgent')
                parameters = {{
                    "type": "object",
                    "properties": {{
                        "message": {{"type": "string", "description": "User's request for the sub-agent"}},
                        "additional_context": {{"type": "string", "description": "Extra context for better answers"}},
                        "top_k": {{"type": "integer", "default": 5}},
                        "similarity_threshold": {{"type": "number", "default": 0.3}}
                    }},
                    "required": ["message", "additional_context"]
                }}
                tools.append({"name": name, "description": cfg.get('description') or f"Sub-agent: {name}", "input_schema": parameters})
                # Exported tools with schemas
                for t in _load_tools_manifest():
                    t_name = t.get('name')
                    t_desc = t.get('description') or (f"Tool: {t_name}" if t_name else "Tool")
                    t_params = t.get('parameters') or {"type": "object", "properties": {}}
                    if t_name and isinstance(t_params, dict):
                        tools.append({"name": t_name, "description": t_desc, "input_schema": t_params})
                return tools

            def _detect_kb_embedding() -> str:
                # Read embedding model from kbs.json if available; fallback to env or default
                try:
                    with open(os.path.join('config', 'kbs.json'), 'r', encoding='utf-8') as f:
                        kbs = json.load(f) or []
                    if isinstance(kbs, list) and len(kbs) > 0:
                        model = kbs[0].get('embedding_model')
                        if model:
                            return model
                except Exception:
                    pass
                return os.getenv('OPENAI_EMBEDDING_MODEL', 'text-embedding-3-small')

            def _openai_embed(texts: List[str], model: str | None = None) -> List[List[float]]:
                if OpenAI is None:
                    raise RuntimeError("openai package not available")
                api_key = os.getenv('OPENAI_API_KEY')
                if not api_key:
                    raise RuntimeError("OPENAI_API_KEY not set")
                client = OpenAI(api_key=api_key)
                use_model = model or _detect_kb_embedding()
                resp = client.embeddings.create(model=use_model, input=texts)
                return [d.embedding for d in resp.data]

            def _faiss_search(query_vec: List[float], kb_dir: str, top_k: int, threshold: float) -> List[Dict[str, Any]]:
                if faiss is None:
                    return []
                import numpy as np
                idx_path = os.path.join(kb_dir, 'index.faiss')
                doc_map_path = os.path.join(kb_dir, 'doc_map.json')
                if not os.path.exists(idx_path) or not os.path.exists(doc_map_path):
                    return []
                index = faiss.read_index(idx_path)
                q = np.array([query_vec], dtype=np.float32)
                distances, ids = index.search(q, top_k)
                with open(doc_map_path, 'r', encoding='utf-8') as f:
                    doc_map = json.load(f)
                results = []
                for d, i in zip(distances[0], ids[0]):
                    if int(i) == -1:
                        continue
                    # Convert L2 distance to similarity in [0,1] approx
                    sim = 1.0 / (1.0 + float(d)) if not math.isnan(float(d)) else 0.0
                    if sim < threshold:
                        continue
                    doc = doc_map.get(str(int(i))) or doc_map.get(int(i))
                    if not doc:
                        continue
                    results.append({"content": doc.get("content", ""), "metadata": doc.get("metadata", {{}}), "similarity": sim})
                return results

            def _pgvector_search(query_vec: List[float], top_k: int, threshold: float) -> List[Dict[str, Any]]:
                if psycopg2 is None:
                    return []
                dsn = os.getenv('PG_DSN')
                if not dsn:
                    host = os.getenv('PG_HOST', 'localhost')
                    port = os.getenv('PG_PORT', '5432')
                    user = os.getenv('PG_USER', 'postgres')
                    password = os.getenv('PG_PASSWORD', '')
                    database = os.getenv('PG_DATABASE', 'postgres')
                    dsn = f"host={host} port={port} user={user} password={password} dbname={database}"
                conn = psycopg2.connect(dsn)
                try:
                    cur = conn.cursor()
                    # Use cosine similarity: 1 - (embedding <=> query)
                    vec_literal = '[' + ', '.join(str(float(x)) for x in query_vec) + ']'
                    sql = '''
                        SELECT id, content, metadata::text, 1 - (embedding <=> %s::vector) AS similarity
                        FROM kb_documents
                        ORDER BY similarity DESC NULLS LAST, id ASC
                        LIMIT %s
                    '''
                    cur.execute(sql, (vec_literal, int(top_k)))
                    rows = cur.fetchall()
                    results = []
                    for rid, content, metadata_text, sim in rows:
                        sim = float(sim) if sim is not None else 0.0
                        if sim < threshold:
                            continue
                        try:
                            md = json.loads(metadata_text) if metadata_text else {{}}
                        except Exception:
                            md = {{}}
                        results.append({"id": rid, "content": content, "metadata": md, "similarity": sim})
                    return results
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass

            def _gather_kb_context(message: str, top_k: int, threshold: float) -> str:
                # Embed message
                query_vec = _openai_embed([message])[0]
                # Search FAISS KBs bundled under kb_data
                aggregated = []
                kb_root = os.path.join(os.getcwd(), 'kb_data')
                if os.path.isdir(kb_root):
                    for name in os.listdir(kb_root):
                        kb_dir = os.path.join(kb_root, name)
                        if os.path.isdir(kb_dir):
                            aggregated.extend(_faiss_search(query_vec, kb_dir, top_k, threshold))
                # Optionally search PGVector if configured
                if os.getenv('PG_HOST') or os.getenv('PG_DSN'):
                    aggregated.extend(_pgvector_search(query_vec, top_k, threshold))
                # Format context
                if not aggregated:
                    return ""
                # Deduplicate by content
                seen = set()
                items = []
                for r in sorted(aggregated, key=lambda x: x.get('similarity', 0), reverse=True)[:top_k]:
                    c = (r.get('content') or '').strip()
                    if not c or c in seen:
                        continue
                    seen.add(c)
                    items.append(f"- {c}")
                return "\n".join(items)

            def _chat_completion(prompt: str, model: str, temperature: float = 0.3) -> str:
                if OpenAI is None:
                    raise RuntimeError("openai package not available")
                api_key = os.getenv('OPENAI_API_KEY')
                if not api_key:
                    raise RuntimeError("OPENAI_API_KEY not set")
                client = OpenAI(api_key=api_key)
                resp = client.chat.completions.create(
                    model=model,
                    temperature=temperature,
                    messages=[
                        {"role": "system", "content": "You are a helpful sub-agent."},
                        {"role": "user", "content": prompt}
                    ]
                )
                return resp.choices[0].message.content or ""

            def run_subagent(cfg: Dict[str, Any], params: Dict[str, Any]) -> Dict[str, Any]:
                message = params.get('message', '')
                additional_context = params.get('additional_context', '')
                top_k = int(params.get('top_k', 5) or 5)
                threshold = float(params.get('similarity_threshold', 0.3) or 0.3)
                # Build KB context
                kb_context = _gather_kb_context(message, top_k, threshold)
                # Compose prompt
                prompt_parts = []
                if additional_context:
                    prompt_parts.append(f"Additional context:\n{additional_context}")
                if kb_context:
                    prompt_parts.append(f"Relevant knowledge base snippets:\n{kb_context}")
                prompt_parts.append(f"User request:\n{message}")
                prompt = "\n\n".join(p for p in prompt_parts if p)
                # Model config
                llm_cfg = cfg.get('llm_config') or {}
                model = llm_cfg.get('model') or os.getenv('OPENAI_MODEL', 'gpt-4o-mini')
                temperature = float(llm_cfg.get('temperature') or 0.3)
                answer = _chat_completion(prompt, model=model, temperature=temperature)
                return {"result": answer}

            def main():
                load_dotenv()
                cfg = load_config()
                for line in sys.stdin:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        req = json.loads(line)
                        method = req.get('method')
                        if method == 'tools/list':
                            result = list_tools(cfg)
                        elif method == 'tools/call':
                            params = req.get('params') or {}
                            tool_name = params.get('tool') or params.get('name')
                            if not tool_name or tool_name == cfg.get('name'):
                                result = run_subagent(cfg, params)
                            else:
                                # Try dynamic handler import
                                try:
                                    safe_name = ''.join([c if (str(c).isalnum() or c == '_') else '_' for c in tool_name])
                                    hp = os.path.join(os.getcwd(), 'handlers', 'tools')
                                    if hp not in sys.path:
                                        sys.path.insert(0, hp)
                                    mod = __import__(safe_name)
                                    fn = getattr(mod, safe_name, None) or getattr(mod, 'main', None)
                                    if callable(fn):
                                        arg_keys = [k for k in params.keys() if k not in ('tool', 'name')]
                                        arg_obj = {k: params[k] for k in arg_keys}
                                        out = fn(**arg_obj) if isinstance(arg_obj, dict) else fn(arg_obj)
                                        result = {"result": out}
                                    else:
                                        result = {"result": f"No callable found in handlers/tools/{safe_name}.py. Define function '{safe_name}(**kwargs)' or 'main(**kwargs)'."}
                                except Exception as e:
                                    result = {"result": f"Error calling tool '{tool_name}': {e}"}
                        else:
                            result = {"error": f"Unknown method: {method}"}
                        resp = {"jsonrpc": "2.0", "id": req.get('id'), "result": result}
                        sys.stdout.write(json.dumps(resp) + "\n")
                        sys.stdout.flush()
                    except Exception as e:
                        err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": str(e)}}
                        sys.stdout.write(json.dumps(err) + "\n")
                        sys.stdout.flush()

            if __name__ == '__main__':
                main()
            """
            )
            zf.writestr("mcp_server.py", server_py)

            # Optional service shims
            if options.include_services:
                services_init = """# Service adapters for exported MCP server\n"""
                zf.writestr("services/__init__.py", services_init)

                # Salesforce adapter
                if any(
                    s.lower().startswith("salesforce") for s in options.include_services
                ):
                    salesforce_py = textwrap.dedent(
                        """
                    import os
                    from dotenv import load_dotenv
                    from simple_salesforce import Salesforce

                    def get_salesforce_client():
                        load_dotenv()
                        access_token = os.getenv("SALESFORCE_ACCESS_TOKEN")
                        instance_url = os.getenv("SALESFORCE_INSTANCE_URL")
                        if not access_token or not instance_url:
                            raise RuntimeError("Missing Salesforce credentials in environment")
                        return Salesforce(instance_url=instance_url.rstrip('/'), session_id=access_token)
                    """
                    )
                    zf.writestr("services/salesforce.py", salesforce_py)

        buf.seek(0)

        from fastapi.responses import StreamingResponse

        filename = f"mcp_server_{sub_cfg.name.replace(' ', '_')}.zip"
        return StreamingResponse(
            buf,
            media_type="application/zip",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error exporting MCP bundle: {e}")
        raise HTTPException(status_code=500, detail=str(e))
