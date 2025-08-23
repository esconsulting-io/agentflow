"""
Agent Management Endpoints.

This module contains endpoints for managing agents, tools, and sub-agents:
- GET agent info, config, and listings
- POST to register tools and sub-agents
- DELETE to remove tools and sub-agents
"""

from __future__ import annotations

from typing import List
from fastapi import APIRouter, HTTPException, Path

from framework.models.agent_models import (
    AgentInfo,
    AgentInfoResponse,
    SubAgentInfo,
    SubAgentInfoResponse,
)
from .shared import (
    ToolInfo, ToolInfoResponse, AgentConfigResponse, SubAgentConfigResponse,
    ToolRegistrationRequest, ToolGenerationRequest, ToolDryRunRequest, ToolPersistenceRequest,
    SubAgentRegistrationRequest, SubAgentToolRegistrationRequest,
    get_agent_by_id, get_agent_registry, logger
)
from framework.agents.sub_agent import SubAgent
from framework.models.approval_models import ApprovalConfig
from pydantic import BaseModel

# Create router
router = APIRouter(prefix="/agent", tags=["agent-management"])

# =============================================================================
# AGENT MANAGEMENT
# =============================================================================

@router.get("/{agent_id}", response_model=AgentInfo)
async def get_agent_info(
    agent_id: str = Path(..., description="The agent ID")
):
    """Get basic information about an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Get counts
        tool_count = len(agent.list_tools()) if hasattr(agent, 'list_tools') else 0
        sub_agent_count = len(agent.list_sub_agents()) if hasattr(agent, 'list_sub_agents') else 0
        
        # Get capabilities from agent config
        capabilities = {
            "retrieval": getattr(agent.config, 'enable_retrieval', False),
            "planning": getattr(agent.config, 'enable_planning', False),
            "reasoning": getattr(agent.config, 'enable_reasoning', False),
            "reflection": getattr(agent.config, 'enable_reflection', False)
        }
        
        return AgentInfo(
            id=agent_id,  # Use the agent_id from the URL path
            name=agent.name,
            description=getattr(agent, 'description', None),
            icon=getattr(agent, 'icon', None),
            tool_count=tool_count,
            sub_agent_count=sub_agent_count,
            capabilities=capabilities
        )
    except HTTPException:
        # Re-raise HTTPExceptions (like 404) without wrapping
        raise
    except Exception as e:
        logger.error(f"Error getting agent info: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/", response_model=List[AgentInfo])
async def list_agents():
    """List all registered agents."""
    try:
        registry = get_agent_registry()
        agents_info = []
        for agent_id, agent in registry.list_all():
            tool_count = len(agent.list_tools()) if hasattr(agent, 'list_tools') else 0
            sub_agent_count = len(agent.list_sub_agents()) if hasattr(agent, 'list_sub_agents') else 0
            capabilities = {
                "retrieval": getattr(agent.config, 'enable_retrieval', False),
                "planning": getattr(agent.config, 'enable_planning', False),
                "reasoning": getattr(agent.config, 'enable_reasoning', False),
                "reflection": getattr(agent.config, 'enable_reflection', False)
            }
            agents_info.append(AgentInfo(
                id=agent_id,
                name=agent.name,
                description=getattr(agent, 'description', None),
                icon=getattr(agent, 'icon', None),
                tool_count=tool_count,
                sub_agent_count=sub_agent_count,
                capabilities=capabilities
            ))
        return agents_info
    except Exception as e:
        logger.error(f"Error listing agents: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.delete("/{agent_id}")
async def remove_agent(
    agent_id: str = Path(..., description="The agent ID")
):
    """Remove an agent from the registry."""
    try:
        from .shared import get_agent_registry
        registry = get_agent_registry()
        
        if not registry.get_by_id(agent_id):
            raise HTTPException(status_code=404, detail=f"Agent with ID '{agent_id}' not found")
        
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
        elif hasattr(config_obj, '__dict__'):
            return {k: v for k, v in config_obj.__dict__.items() if not k.startswith('_')}
        else:
            return {}
    
    return AgentConfigResponse(
        name=agent.name,
        description=getattr(agent, 'description', None),
        icon=getattr(agent, 'icon', None),
        llm_config=config_to_dict(getattr(agent, 'llm_config', {})),
        system_prompt=getattr(agent, 'system_prompt', ''),
        custom_instructions=getattr(agent, 'custom_instructions', None),
        additional_context=getattr(agent, 'additional_context', None),
        examples=getattr(agent, 'examples', None),
        max_turns=getattr(agent, 'max_turns', 10),
        enable_planning=getattr(agent, 'enable_planning', False),
        enable_reasoning=getattr(agent, 'enable_reasoning', False),
        enable_reflection=getattr(agent, 'enable_reflection', False),
        enable_retrieval=getattr(agent, 'enable_retrieval', False),
        max_reflection_attempts=getattr(agent, 'max_reflection_attempts', 3),
        planning_config=config_to_dict(getattr(agent, 'planning_config', {})),
        reasoning_config=config_to_dict(getattr(agent, 'reasoning_config', {})),
        reflection_config=config_to_dict(getattr(agent, 'reflection_config', {})),
        retrieval_config=config_to_dict(getattr(agent, 'retrieval_config', {})),
        knowledge_bases=getattr(agent, 'knowledge_bases', None),
        tool_count=len(agent.get_tools()) if hasattr(agent, 'get_tools') else 0,
        sub_agent_count=len(agent.get_sub_agents()) if hasattr(agent, 'get_sub_agents') else 0
    )

# =============================================================================
# TOOL MANAGEMENT
# =============================================================================

@router.get("/{agent_id}/tools", response_model=List[ToolInfo])
async def list_tools(
    agent_id: str = Path(..., description="The agent ID")
):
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
    tool_identifier: str = Path(..., description="The tool ID or name")
):
    """Get detailed information about a specific tool."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Get the tool object using either ID or name
        tool = agent.tool_manager.get_tool_by_identifier(tool_identifier)
        
        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
        
        # Get the tool definition which contains the parameters
        tool_definition = tool.get_tool_definition()
        parameters = tool_definition.get("function", {}).get("parameters", {})
        
        return ToolInfoResponse(
            id=getattr(tool, 'id', tool.name),  # Use ID if available, fallback to name
            name=tool.name,
            description=tool.description or "",
            parameters=parameters,
            group=getattr(tool, 'group', None),
            tags=getattr(tool, 'tags', []),
            examples=tool.get_examples(),
            requires_approval=bool(tool.requires_approval()) if hasattr(tool, 'requires_approval') else None
        )
    except HTTPException:
        # Re-raise HTTPExceptions (like 404) without wrapping
        raise
    except Exception as e:
        logger.error(f"Error getting tool info: {e}")
        raise HTTPException(status_code=500, detail=str(e))

from pydantic import BaseModel

class ToolApprovalUpdate(BaseModel):
    enabled: bool
    timeout: int = 300

@router.put("/{agent_id}/tools/{tool_identifier}/approval")
async def update_tool_approval(
    agent_id: str,
    tool_identifier: str,
    update: ToolApprovalUpdate
):
    try:
        agent = get_agent_by_id(agent_id)
        tool = agent.tool_manager.get_tool_by_identifier(tool_identifier)
        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
        if update.enabled:
            tool.approval_config = ApprovalConfig(enabled=True, timeout=update.timeout or 300)
        else:
            tool.approval_config = None
        return {"success": True, "requires_approval": bool(getattr(tool, 'requires_approval') and tool.requires_approval())}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to update tool approval: {e}")
        raise HTTPException(status_code=500, detail=str(e))

# =============================================================================
# SUB-AGENT MANAGEMENT
# =============================================================================

@router.get("/{agent_id}/subagents", response_model=List[SubAgentInfo])
async def list_sub_agents(
    agent_id: str = Path(..., description="The agent ID")
):
    """List all sub-agents available to an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        sub_agents = []
        agent_sub_agents = agent.get_sub_agents()
        for sub_agent in agent_sub_agents:
            # Get tool schema from sub-agent if available
            tool_schema = {}
            if hasattr(sub_agent, 'get_tool_definition'):
                try:
                    tool_definition = sub_agent.get_tool_definition()
                    tool_schema = tool_definition.get("function", {}).get("parameters", {})
                except Exception:
                    tool_schema = {}
            
            sub_agents.append(SubAgentInfo(
                id=getattr(sub_agent, 'id', sub_agent.name),  # Fallback to name for backward compatibility
                name=sub_agent.name,
                description=getattr(sub_agent, 'description', None),
                icon=getattr(sub_agent, 'icon', None),
                tool_schema=tool_schema
            ))
        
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
    subagent_id: str = Path(..., description="The sub-agent ID")
):
    """Get detailed information about a specific sub-agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Find the sub-agent using ID
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
        
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
        
        # Get tool schema from sub-agent if available
        tool_schema = {}
        if hasattr(sub_agent, 'get_tool_definition'):
            try:
                tool_definition = getattr(sub_agent, 'get_tool_definition')()
                tool_schema = tool_definition.get("function", {}).get("parameters", {})
            except Exception:
                tool_schema = {}
        
        return SubAgentInfoResponse(
            id=getattr(sub_agent, 'id', sub_agent.name),  # Fallback to name for backward compatibility
            name=sub_agent.name,
            description=getattr(sub_agent, 'description', None),
            icon=getattr(sub_agent, 'icon', None),
            tool_schema=tool_schema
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
    agent_id: str = Path(..., description="The agent ID")
):
    """Register a new tool with an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Import Tool class
        from framework.tools.tool import Tool
        from framework.models.approval_models import ApprovalConfig
        
        # Create tool instance
        approval_cfg = ApprovalConfig(enabled=True) if request.require_approval else None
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
            **tool_kwargs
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
        
        return {"message": f"Tool '{request.name}' registered successfully with agent '{agent_id}'"}
    except Exception as e:
        logger.error(f"Error registering tool: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# -----------------------------------------------------------------------------
# Tool Generation via LLM
# -----------------------------------------------------------------------------

@router.post("/{agent_id}/tools/generate")
async def generate_tool_code(
    request: ToolGenerationRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Generate Python function code for a tool using the configured LLM service."""
    try:
        # Access LLM service via ServiceRegistry to align with existing design
        from framework.services import ServiceRegistry
        llm_service = ServiceRegistry.get('llm_service')

        # Build prompt using specification and optional inputs/output
        spec = request.specification.strip()
        name_hint = f"\nDesired name: {request.name}" if request.name else ""
        desc_hint = f"\nDesired description: {request.description}" if request.description else ""
        approval_hint = "\nThis tool requires human approval before execution." if request.require_approval else ""
        inputs_hint = f"\nInputs (JSON): {request.inputs}" if request.inputs else ""
        output_hint = f"\nOutput structure (JSON Schema): {request.output_structure}" if request.output_structure else ""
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
            model=model or 'openai/gpt-4o',
            temperature=temperature,
            stream=False
        )
        # Robust content extraction across providers/shapes
        content = None
        try:
            if hasattr(response, 'choices'):
                choice0 = response.choices[0]
                if hasattr(choice0, 'message') and hasattr(choice0.message, 'content'):
                    content = choice0.message.content
                elif hasattr(choice0, 'delta') and hasattr(choice0.delta, 'content'):
                    content = choice0.delta.content
            elif isinstance(response, dict):
                choices = response.get('choices') or []
                if choices:
                    msg = choices[0].get('message') or {}
                    content = msg.get('content')
        except Exception:
            content = None
        if content is None and isinstance(response, str):
            content = response
        if not content:
            # Last-resort fallback: return a scaffold so UI doesn't break
            scaffold = (
                "def generated_tool(input: str) -> dict:\n"
                "    \"\"\"Generated scaffold. Replace with real logic.\n\n"
                "    Returns:\n"
                "        dict: result\n"
                "    \"\"\"\n"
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
                    if t in {"int", "float"}: return "number"
                    if t in {"str", "path", "text"}: return "string"
                    if t in {"bool", "boolean"}: return "boolean"
                    if t in {"list", "tuple", "set", "sequence"}: return "array"
                    if t in {"dict", "mapping"}: return "object"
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
            "args_schema": args_schema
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
    request: ToolDryRunRequest,
    agent_id: str = Path(..., description="The agent ID")
):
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
            args_schema=request.args_schema if request.args_schema else None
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
    agent_id: str = Path(..., description="The agent ID")
):
    """Persist tool code to tools/user/ as a decorated module for auto-discovery on restart."""
    try:
        import os
        base_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        tools_user_dir = os.path.join(base_dir, 'tools', 'user')
        os.makedirs(tools_user_dir, exist_ok=True)
        filename = (request.module_name or request.name.lower().replace(' ', '_')) + '.py'
        path = os.path.join(tools_user_dir, filename)

        decorator_lines = [
            "from framework.decorators import tool",
            "",
            f"@tool(name=\"{request.name}\", description=\"{request.description}\", icon=\"{request.icon or ''}\", icon_color=\"{request.icon_color or ''}\")",
        ]
        code = request.function_code.strip()
        contents = "\n".join(decorator_lines) + "\n" + code + "\n"
        with open(path, 'w', encoding='utf-8') as f:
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
    tool_identifier: str = Path(..., description="The tool ID or name")
):
    """Unregister a tool from an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Get the tool first to find its name for removal
        tool = agent.tool_manager.get_tool_by_identifier(tool_identifier)
        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
        
        # Remove tool from agent using its name (internal storage key)
        success = agent.tool_manager.remove_tool(tool.name)
        
        if success:
            return {"message": f"Tool '{tool.name}' unregistered successfully from agent '{agent_id}'"}
        else:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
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
        llm_config=request.llm_config,
        enable_retrieval=request.enable_retrieval,
        enable_planning=request.enable_planning,
        enable_reasoning=request.enable_reasoning,
        enable_reflection=request.enable_reflection
    )

# =============================================================================
# SUB-AGENT REGISTRATION
# =============================================================================

@router.post("/{agent_id}/subagents")
async def register_sub_agent(
    request: SubAgentRegistrationRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Register a sub-agent with an agent (registry-based or dynamic creation)."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # DETECTION LOGIC: llm_config presence indicates dynamic creation
        if request.llm_config:
            # Dynamic creation mode - create sub-agent from frontend config
            sub_agent = create_dynamic_sub_agent(request)
            logger.info(f"Created dynamic sub-agent '{request.name}' with config: {request.llm_config}")
        else:
            # Registry lookup mode - existing behavior
            registry = get_agent_registry()
            sub_agent = registry.get_by_name(request.name)
            if not sub_agent:
                raise HTTPException(status_code=404, detail=f"Sub-agent '{request.name}' not found in registry")
            logger.info(f"Retrieved sub-agent '{request.name}' from registry")
        
        # Common registration path (unchanged)
        agent.register_sub_agent(sub_agent)
        
        return {"message": f"Sub-agent '{request.name}' registered successfully with agent '{agent_id}'"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error registering sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.delete("/{agent_id}/subagents/{subagent_id}")
async def unregister_sub_agent(
    agent_id: str = Path(..., description="The agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID")
):
    """Unregister a sub-agent from an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Find the sub-agent first
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
        
        # Remove sub-agent from agent using its name (internal storage key)
        if sub_agent.name in agent._sub_agents:
            del agent._sub_agents[sub_agent.name]
            return {"message": f"Sub-agent '{sub_agent.name}' unregistered successfully from agent '{agent_id}'"}
        else:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error unregistering sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/{agent_id}/subagents/{subagent_id}/tools")
async def get_subagent_tools(agent_id: str, subagent_id: str) -> List[ToolInfo]:
    """Get tools available to a specific sub-agent.
    
    Sub-agents inherit all tools from their master agent plus any sub-agent specific tools.
    This reflects the centralized tool architecture where most tools are registered to MasterAgent.
    """
    try:
        logger.debug(f"Getting sub-agent tools for agent_id={agent_id}, subagent_id={subagent_id}")
        agent = get_agent_by_id(agent_id)
        logger.debug(f"Found agent: {agent.name}")
        
        # Find the sub-agent using ID
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
        logger.debug(f"Sub-agent found: {sub_agent is not None}")
        
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
        
        logger.debug(f"Sub-agent name: {sub_agent.name}")
        
        # Start with tools inherited from master agent (the centralized tool repository)
        inherited_tools = []
        inherited_tool_ids = set()
        
        if hasattr(agent, 'tool_manager') and agent.tool_manager:
            try:
                logger.debug(f"Getting inherited tools from master agent '{agent.name}'")
                inherited_tools_api = agent.tool_manager.list_tools(format="api")
                inherited_tools = [ToolInfo(**tool_dict) for tool_dict in inherited_tools_api]
                inherited_tool_ids = {tool.id for tool in inherited_tools if hasattr(tool, 'id')}
                logger.debug(f"Sub-agent inherits {len(inherited_tools)} tools from master agent")
            except Exception as master_error:
                logger.warning(f"Failed to get inherited tools from master agent: {master_error}")
                inherited_tools = []
        
        # Add any sub-agent specific tools (avoiding duplicates)
        subagent_specific_tools = []
        if hasattr(sub_agent, 'tool_manager') and sub_agent.tool_manager:
            try:
                logger.debug(f"Getting sub-agent specific tools")
                subagent_tools_api = sub_agent.tool_manager.list_tools(format="api")
                for tool_dict in subagent_tools_api:
                    tool = ToolInfo(**tool_dict)
                    # Only add if not already inherited (avoid duplicates)
                    if not hasattr(tool, 'id') or tool.id not in inherited_tool_ids:
                        subagent_specific_tools.append(tool)
                logger.debug(f"Sub-agent has {len(subagent_specific_tools)} specific tools")
            except Exception as subagent_error:
                logger.warning(f"Failed to get sub-agent specific tools: {subagent_error}")
                subagent_specific_tools = []
        
        # Combine inherited tools + sub-agent specific tools
        all_tools = inherited_tools + subagent_specific_tools
        
        logger.debug(f"Returning {len(all_tools)} total tools for sub-agent {subagent_id} "
                    f"({len(inherited_tools)} inherited + {len(subagent_specific_tools)} specific)")
        return all_tools
        
    except HTTPException:
        # Re-raise HTTPExceptions (like 404) without wrapping
        raise
    except Exception as e:
        logger.error(f"Error getting sub-agent tools: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/subagents/{subagent_id}/tools")
async def register_subagent_tool(
    request: SubAgentToolRegistrationRequest,
    agent_id: str = Path(..., description="The agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID")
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
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
        
        # Look up the existing tool from the master agent
        tool = agent.tool_manager.get_tool_by_identifier(request.tool_identifier)
        
        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{request.tool_identifier}' not found on master agent")
        
        # Check if tool is already registered to sub-agent
        if sub_agent.tool_manager.has_tool_id(tool.id):
            raise HTTPException(status_code=400, detail=f"Tool '{tool.name}' is already registered to sub-agent '{subagent_id}'")
        
        # Register the existing tool instance with sub-agent
        sub_agent.register_tool(tool)
        
        return {"message": f"Tool '{tool.name}' registered successfully with sub-agent '{subagent_id}'"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error registering tool to sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/subagents/{subagent_id}/tools/create")
async def create_subagent_tool(
    request: ToolRegistrationRequest,
    agent_id: str = Path(..., description="The agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID")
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
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
        
        # Import Tool class
        from framework.tools.tool import Tool
        
        # Create tool instance
        tool = Tool(
            name=request.name,
            description=request.description,
            function_code=request.function_code,
            tags=request.tags,
            group=request.group
        )
        
        # Register with sub-agent (SubAgent inherits register_tool from Agent)
        sub_agent.register_tool(tool)
        
        return {"message": f"Tool '{request.name}' created and registered successfully with sub-agent '{subagent_id}'"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating tool for sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.delete("/{agent_id}/subagents/{subagent_id}/tools/{tool_identifier}")
async def unregister_subagent_tool(
    agent_id: str = Path(..., description="The agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID"),
    tool_identifier: str = Path(..., description="The tool ID or name")
):
    """Unregister a tool from a sub-agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Find the sub-agent using ID
        sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
        
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
        
        # Get the tool first to find its name for removal
        tool = sub_agent.tool_manager.get_tool_by_identifier(tool_identifier)
        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found on sub-agent '{subagent_id}'")
        
        # Remove tool from sub-agent using its name (internal storage key)
        success = sub_agent.tool_manager.remove_tool(tool.name)
        
        if success:
            return {"message": f"Tool '{tool.name}' unregistered successfully from sub-agent '{subagent_id}'"}
        else:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found on sub-agent '{subagent_id}'")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error unregistering tool from sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/{agent_id}/subagents/{subagent_id}/config", response_model=SubAgentConfigResponse)
async def get_subagent_config(agent_id: str, subagent_id: str) -> SubAgentConfigResponse:
    """Get complete sub-agent configuration."""
    agent = get_agent_by_id(agent_id)
    
    def config_to_dict(config_obj):
        """Convert config object to dict, handling both dict and object types."""
        if isinstance(config_obj, dict):
            return config_obj
        elif hasattr(config_obj, '__dict__'):
            return {k: v for k, v in config_obj.__dict__.items() if not k.startswith('_')}
        else:
            return {}
    
    # Find the sub-agent using either ID or name
    sub_agent = agent.get_sub_agent_by_identifier(subagent_id)
    
    if not sub_agent:
        raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")
    
    return SubAgentConfigResponse(
        name=sub_agent.name,
        description=getattr(sub_agent, 'description', None),
        icon=getattr(sub_agent, 'icon', None),
        llm_config=config_to_dict(getattr(sub_agent, 'llm_config', {})),
        system_prompt=getattr(sub_agent, 'system_prompt', ''),
        custom_instructions=getattr(sub_agent, 'custom_instructions', None),
        additional_context=getattr(sub_agent, 'additional_context', None),
        examples=getattr(sub_agent, 'examples', None),
        max_turns=getattr(sub_agent, 'max_turns', 10),
        enable_planning=getattr(sub_agent, 'enable_planning', False),
        enable_reasoning=getattr(sub_agent, 'enable_reasoning', False),
        enable_reflection=getattr(sub_agent, 'enable_reflection', False),
        enable_retrieval=getattr(sub_agent, 'enable_retrieval', False),
        max_reflection_attempts=getattr(sub_agent, 'max_reflection_attempts', 3),
        planning_config=config_to_dict(getattr(sub_agent, 'planning_config', {})),
        reasoning_config=config_to_dict(getattr(sub_agent, 'reasoning_config', {})),
        reflection_config=config_to_dict(getattr(sub_agent, 'reflection_config', {})),
        retrieval_config=config_to_dict(getattr(sub_agent, 'retrieval_config', {})),
        knowledge_bases=getattr(sub_agent, 'knowledge_bases', None),
        tool_count=len(sub_agent.tool_manager.list_tools()) if hasattr(sub_agent, 'tool_manager') else 0,
        sub_agent_count=0  # Sub-agents don't have nested sub-agents
    ) 