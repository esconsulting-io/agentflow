# """
# Simple Progress Helper for Tools

# Provides a clean API for tools to emit progress updates as proper MessageChunks.
# Automatically detects execution context from the current tool execution for proper contextualization.
# Supports container grouping for related progress updates.
# """

# import uuid
# import json
# from typing import Any, Optional, Dict, List
# from contextvars import ContextVar
# from framework.models.stream_models import MessageChunk
# from framework.models.enums import ChunkStage, ChunkState, ExecutionType, ChunkStatus
# from datetime import datetime

# # Context variable to store current tool execution context
# _tool_execution_context: ContextVar[Optional[Dict[str, Any]]] = ContextVar('tool_execution_context', default=None)


# def set_tool_execution_context(context: Dict[str, Any]) -> None:
#     """
#     Set the current tool execution context for progress tracking.
#     Called by ToolExecutor during tool execution.
    
#     Args:
#         context: Dictionary containing execution context (conversation_id, message_id, etc.)
#     """
#     _tool_execution_context.set(context)


# def clear_tool_execution_context() -> None:
#     """Clear the current tool execution context."""
#     _tool_execution_context.set(None)


# def get_context() -> Dict[str, Any]:
#     """
#     Get current tool execution context.
    
#     Returns:
#         Dict containing execution context (conversation_id, message_id, etc.)
        
#     Raises:
#         RuntimeError: If called outside tool execution context
        
#     Example:
#         context = get_context()
#         conversation_id = context["conversation_id"]
#         agent_name = context["invoking_agent_name"]
#     """
#     context = _tool_execution_context.get()
#     if not context:
#         raise RuntimeError("get_context() can only be used inside @tool functions")
#     return context


# def get_tool_manager():
#     """
#     Get the ToolManager for the current execution context.
    
#     Returns:
#         ToolManager instance for accessing other tools
        
#     Raises:
#         RuntimeError: If called outside tool execution context
        
#     Example:
#         tool_manager = get_tool_manager()
#         web_search_tool = tool_manager.get_tool("search_web")
#     """
#     context = _tool_execution_context.get()
#     if not context:
#         raise RuntimeError("get_tool_manager() can only be used inside @tool functions")
    
#     tool_executor = context.get("tool_executor")
#     if not tool_executor:
#         raise RuntimeError("Tool executor not available in execution context")
        
#     return tool_executor.tool_manager


# def get_llm_service():
#     """
#     Get the LLM service for making direct LLM calls from tools.
    
#     Returns:
#         LLMService instance for making LLM calls
        
#     Raises:
#         RuntimeError: If called outside tool execution context or LLM service not available
        
#     Example:
#         llm_service = get_llm_service()
#         response = await llm_service.create_chat_completion(
#             messages=[{"role": "user", "content": "Analyze this data"}],
#             model="gpt-4o-mini"
#         )
#     """
#     context = _tool_execution_context.get()
#     if not context:
#         raise RuntimeError("get_llm_service() can only be used inside @tool functions")
    
#     # Get LLM service from registry (same way agents do)
#     try:
#         from framework.services import ServiceRegistry
#         from framework.llm.llm_service import LLMService
#         return ServiceRegistry.get('llm_service', LLMService)
#     except (ImportError, ValueError) as e:
#         raise RuntimeError(f"LLM service not available: {e}")


# def get_agent_config():
#     """
#     Get the current agent's configuration for accessing LLM settings.
    
#     Returns:
#         Dict containing agent configuration with LLM settings
        
#     Raises:
#         RuntimeError: If called outside tool execution context
        
#     Example:
#         config = get_agent_config()
#         default_model = config.get("llm_config", {}).get("model", "gpt-4o-mini")
#         temperature = config.get("llm_config", {}).get("temperature", 0.7)
#     """
#     context = _tool_execution_context.get()
#     if not context:
#         raise RuntimeError("get_agent_config() can only be used inside @tool functions")
    
#     agent_name = context.get("invoking_agent_name", "unknown")
    
#     # Get agent from registry to access its configuration
#     try:
#         from framework.registry import agent_registry
#         agent_instance = agent_registry.get(agent_name)
        
#         if agent_instance and hasattr(agent_instance, 'config'):
#             # Return the agent's full configuration
#             config_dict = {}
            
#             # Add LLM configuration if available
#             if hasattr(agent_instance.config, 'llm_config'):
#                 config_dict["llm_config"] = agent_instance.config.llm_config
                
#             # Add other useful config sections
#             if hasattr(agent_instance.config, 'planning_config'):
#                 config_dict["planning_config"] = agent_instance.config.planning_config
#             if hasattr(agent_instance.config, 'reasoning_config'):
#                 config_dict["reasoning_config"] = agent_instance.config.reasoning_config
#             if hasattr(agent_instance.config, 'reflection_config'):
#                 config_dict["reflection_config"] = agent_instance.config.reflection_config
                
#             return config_dict
#         else:
#             # Fallback for agents without detailed config
#             return {"llm_config": {"model": "gpt-4o-mini", "temperature": 0.7}}
            
#     except (ImportError, AttributeError) as e:
#         # Fallback if registry not available or agent not found
#         return {"llm_config": {"model": "gpt-4o-mini", "temperature": 0.7}}


# def progress(message: str, call_name: Optional[str] = None, container: Optional[str] = None, **kwargs) -> List[MessageChunk]:
#     """
#     Create progress MessageChunk(s) with automatic execution context detection and optional container grouping.
    
#     Args:
#         message (str): Human-readable progress message
#         call_name (str, optional): Custom call name for status indicator. 
#                                  If not provided, uses parent tool name or message.
#         container (str, optional): Container name for grouping related progress updates.
#                                  If provided, progress updates with the same container name 
#                                  will be grouped together in the UI.
#         **kwargs: Any additional data (metadata, assets, step counts, etc.)
        
#     Returns:
#         List[MessageChunk]: List of chunks (may include START chunk for new containers + PROGRESS chunk)
        
#     Example:
#         # Individual progress updates (current behavior)
#         yield progress("Analyzing data...")  
        
#         # Grouped progress updates (new behavior)
#         yield from progress("Step 1...", container="data_processing")
#         yield from progress("Step 2...", container="data_processing") 
#         yield from progress("Report...", container="report_generation")
#     """
#     chunks: List[MessageChunk] = []
    
#     # Get current execution context
#     context = _tool_execution_context.get()
    
#     if context:
#         # Determine call_name with priority order:
#         # 1. Explicit call_name parameter (highest priority)
#         # 2. Container name (if provided)
#         # 3. Parent tool name from context
#         # 4. Tool name from context
#         # 5. Truncated progress message
#         # 6. Fallback to "progress_tracker"
        
#         if call_name:
#             final_call_name = call_name
#         elif container:
#             final_call_name = container.replace("_", " ").title()
#         elif context.get("parent_tool_name"):
#             final_call_name = context["parent_tool_name"]
#         elif context.get("tool_name"):
#             final_call_name = context["tool_name"]
#         else:
#             # Use truncated message as call name
#             final_call_name = message[:30] + "..." if len(message) > 30 else message
        
#         # Use real execution context
#         conversation_id = context["conversation_id"]
#         message_id = context["message_id"]
#         parent_tool_call_id = context["llm_tool_call_id"]
#         root_call_id = context["root_call_id"]
        
#         # Handle container grouping
#         if container:
#             # Track active progress containers
#             active_containers = context.setdefault("active_progress_containers", {})
            
#             # Generate deterministic container call_id
#             container_call_id = f"progress_{container}_{parent_tool_call_id}"
            
#             # Check if this is a new container
#             if container not in active_containers:
#                 # Mark container as active
#                 active_containers[container] = {
#                     "call_id": container_call_id,
#                     "name": final_call_name,
#                     "started_at": datetime.utcnow()
#                 }
                
#                 # Emit START chunk for new container
#                 start_chunk = MessageChunk(
#                     conversation_id=conversation_id,
#                     message_id=message_id,
#                     call_id=container_call_id,
#                     parent_call_id=parent_tool_call_id,
#                     root_call_id=root_call_id,
#                     call_type=ExecutionType.SUB_TOOL,
#                     call_name=final_call_name,
#                     stage=ChunkStage.START,
#                     state=ChunkState.ACTIVE,
#                     content=None,
#                     display_config={
#                         "type": "progress_container",
#                         "title": final_call_name,
#                         "icon": "clock",
#                         "expandable": True,
#                         "start_expanded": True,
#                         "show_in_timeline": True
#                     },
#                     timestamp=datetime.utcnow()
#                 )
#                 chunks.append(start_chunk)
            
#             # Use container call_id for the progress chunk
#             call_id_for_chunk = container_call_id
#             parent_call_id = parent_tool_call_id
#         else:
#             # Individual progress (legacy behavior) - generate unique call_id
#             progress_container_id = context.get("progress_container_id")
#             if not progress_container_id:
#                 progress_container_id = f"progress_{uuid.uuid4().hex[:8]}"
#                 context["progress_container_id"] = progress_container_id
                
#             call_id_for_chunk = progress_container_id
#             parent_call_id = parent_tool_call_id
#     else:
#         # Fallback for tools not executed through ToolExecutor
#         final_call_name = call_name or "progress_tracker"
#         conversation_id = "temp"
#         message_id = "temp"
#         call_id_for_chunk = "temp"
#         root_call_id = "temp"
#         parent_call_id = "temp"
    
#     # Create progress chunk
#     progress_chunk = MessageChunk(
#         conversation_id=conversation_id,
#         message_id=message_id,
#         call_id=call_id_for_chunk,
#         parent_call_id=parent_call_id,
#         root_call_id=root_call_id,
#         call_type=ExecutionType.SUB_TOOL,
#         call_name=final_call_name,
#         stage=ChunkStage.PROGRESS,
#         state=ChunkState.ACTIVE,
#         content={"message": message, **kwargs},
#         display_config={
#             "type": "tool_progress",
#             "show_in_timeline": True
#         },
#         timestamp=datetime.utcnow()
#     )
#     chunks.append(progress_chunk)
    
#     return chunks


# def _emit_progress_container_end_chunks() -> List[MessageChunk]:
#     """
#     Generate END chunks for all active progress containers.
#     Called by ToolExecutor when tool execution completes.
    
#     Returns:
#         List[MessageChunk]: END chunks for active containers
#     """
#     chunks: List[MessageChunk] = []
#     context = _tool_execution_context.get()
    
#     if not context:
#         return chunks
        
#     active_containers = context.get("active_progress_containers", {})
    
#     for container_name, container_info in active_containers.items():
#         end_chunk = MessageChunk(
#             conversation_id=context["conversation_id"],
#             message_id=context["message_id"],
#             call_id=container_info["call_id"],
#             parent_call_id=context["llm_tool_call_id"],
#             root_call_id=context["root_call_id"],
#             call_type=ExecutionType.SUB_TOOL,
#             call_name=container_info["name"],
#             stage=ChunkStage.END,
#             state=ChunkState.COMPLETE,
#             status=ChunkStatus.SUCCESS,
#             content=None,
#             display_config={
#                 "type": "progress_container",
#                 "duration_ms": int((datetime.utcnow() - container_info["started_at"]).total_seconds() * 1000)
#             },
#             timestamp=datetime.utcnow()
#         )
#         chunks.append(end_chunk)
    
#     # Clear active containers
#     context["active_progress_containers"] = {}
    
#     return chunks


# async def call_tool(tool_name: str, **kwargs) -> Any:
#     """
#     Call another tool using current execution context.
    
#     This enables tool composition - any tool can call any other tool and get the result.
#     All progress updates and results are automatically streamed to the frontend.
    
#     Args:
#         tool_name: Name of tool to call
#         **kwargs: Arguments to pass to the tool
        
#     Returns:
#         Tool result (unwrapped from ToolResponse)
        
#     Raises:
#         RuntimeError: If called outside tool execution context
#         ToolNotFoundError: If tool doesn't exist
#         ToolExecutionError: If tool execution fails
        
#     Example:
#         # Inside a tool function:
#         search_results = await call_tool("web_search", query="AI news")
#         analysis = await call_tool("text_analysis", text=search_results)
#     """
#     context = _tool_execution_context.get()
#     if not context:
#         raise RuntimeError("call_tool() can only be used inside @tool functions")
    
#     # Get required components from context
#     tool_executor = context.get("tool_executor")
#     if not tool_executor:
#         raise RuntimeError("Tool executor not available in execution context")
    
#     conversation_id = context["conversation_id"]
#     message_id = context["message_id"]
#     root_call_id = context["root_call_id"]
#     parent_call_id = context["llm_tool_call_id"]  # Current tool becomes parent
#     invoking_agent_name = context.get("invoking_agent_name", "unknown")
    
#     # Generate unique call ID for this sub-tool call
#     sub_call_id = f"sub_call_{uuid.uuid4().hex[:8]}"
    
#     # Use existing execute_tool method - reuses all validation, streaming, error handling
#     tool_response = await tool_executor.execute_tool(
#         tool_name=tool_name,
#         llm_tool_call_id=sub_call_id,
#         args_str=json.dumps(kwargs),  # Convert kwargs to JSON string
#         conversation_id=conversation_id,
#         message_id=message_id,
#         agent_call_id=parent_call_id,
#         agent_root_call_id=root_call_id,
#         invoking_agent_name=invoking_agent_name
#     )
    
#     # Extract and return the actual result
#     if tool_response.error:
#         # ToolExecutor already streamed the error to frontend
#         raise RuntimeError(f"Tool '{tool_name}' failed: {tool_response.error.message}")
    
#     return tool_response.result 