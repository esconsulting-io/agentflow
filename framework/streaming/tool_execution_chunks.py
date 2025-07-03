# TODO: REMOVE - Legacy tool execution chunk utilities
# This entire file is being replaced by the standardized MessageChunk system
# All tool chunk creation should use create_message_chunk() instead

# """
# Tool Execution Chunk Creation with DisplayConfig Support

# Enhanced tool execution chunking that emits rich DisplayConfig metadata
# for backend-driven rendering of tool interfaces using the new event structure.
# """

# from typing import Dict, Any, Optional
# from datetime import datetime
# from framework.models.display_config import (
#     create_tool_execution_display_config,
#     create_tool_result_display_config,
#     create_api_tool_display_config,
#     create_file_tool_display_config
# )
# from framework.models.stream_models import create_universal_stage_chunk
# from framework.utils.stream_id import generate_tool_stream_id


# def create_tool_start_chunk(
#     call_id: str,
#     tool_name: str,
#     arguments: Optional[Dict[str, Any]] = None,
#     tool_description: Optional[str] = None,
#     tool_category: Optional[str] = None,
#     estimated_duration: Optional[str] = None,
#     parent_call_id: Optional[str] = None,
#     root_call_id: Optional[str] = None
# ) -> Dict[str, Any]:
#     """
#     Create enhanced tool start chunk with DisplayConfig metadata using new event structure.
    
#     Args:
#         call_id: Unique call identifier for this tool execution
#         tool_name: Name of the tool being executed
#         arguments: Tool arguments
#         tool_description: Description of what the tool does
#         tool_category: Category of tool ('api', 'file', 'analysis', 'standard')
#         estimated_duration: Estimated execution time
#         parent_call_id: Call ID of the entity that invoked this tool
#         root_call_id: Root call identifier
#     """
#     # Generate stream ID for this tool execution
#     stream_id = generate_tool_stream_id(tool_name, call_id)
    
#     # Determine appropriate DisplayConfig based on tool category
#     metadata = {
#         "tool_name": tool_name,
#         "tool_category": tool_category or "standard",
#         "arguments": arguments,
#         "start_time": datetime.utcnow().isoformat(),
#         "estimated_duration": estimated_duration
#     }
    
#     # Create appropriate DisplayConfig based on tool category
#     if tool_category == "api":
#         # Extract API-specific metadata
#         endpoint = arguments.get("url") or arguments.get("endpoint", "") if arguments else ""
#         method = arguments.get("method", "GET") if arguments else "GET"
#         display_config = create_api_tool_display_config(
#             api_name=tool_name,
#             endpoint=endpoint,
#             method=method,
#             metadata=metadata
#         )
#     elif tool_category == "file":
#         # Extract file operation metadata
#         filename = (arguments.get("filename") or arguments.get("file_path", "file")) if arguments else "file"
#         operation = arguments.get("operation", "process") if arguments else "process"
#         display_config = create_file_tool_display_config(
#             operation=operation,
#             filename=filename,
#             metadata=metadata
#         )
#     else:
#         # Standard tool execution
#         display_config = create_tool_execution_display_config(
#             tool_name=tool_name,
#             tool_description=tool_description,
#             execution_phase="starting",
#             metadata=metadata
#         )
    
#     # Create universal stage chunk
#     chunk = create_universal_stage_chunk(
#         stream_id=stream_id,
#         execution_level="standard_tool",
#         call_id=call_id,
#         stage_name=tool_name,
#         stage_phase="start",
#         content_type="arguments",
#         content_data=arguments or {},
#         parent_call_id=parent_call_id,
#         root_call_id=root_call_id,
#         display_config=display_config.to_dict()
#     )
    
#     return chunk.to_dict()


# def create_tool_progress_chunk(
#     call_id: str,
#     tool_name: str,
#     progress_message: str,
#     phase: Optional[str] = None,
#     percentage: Optional[int] = None,
#     parent_call_id: Optional[str] = None,
#     root_call_id: Optional[str] = None,
#     metadata: Optional[Dict[str, Any]] = None
# ) -> Dict[str, Any]:
#     """
#     Create tool progress chunk with enhanced metadata using new event structure.
    
#     Args:
#         call_id: Unique call identifier for this tool execution
#         tool_name: Name of the tool
#         progress_message: Progress update message
#         phase: Current execution phase
#         percentage: Progress percentage (0-100)
#         parent_call_id: Call ID of the entity that invoked this tool
#         root_call_id: Root call identifier
#         metadata: Additional progress metadata
#     """
#     # Generate stream ID for this tool (should match the start chunk)
#     stream_id = generate_tool_stream_id(tool_name, call_id)
    
#     progress_data = {
#         "message": progress_message,
#         "phase": phase,
#         "percentage": percentage,
#         "metadata": metadata or {}
#     }
    
#     chunk = create_universal_stage_chunk(
#         stream_id=stream_id,
#         execution_level="standard_tool",
#         call_id=call_id,
#         stage_name=tool_name,
#         stage_phase="progress",
#         content_type="progress",
#         content_data=progress_data,
#         parent_call_id=parent_call_id,
#         root_call_id=root_call_id
#     )
    
#     return chunk.to_dict()


# def create_tool_result_chunk(
#     call_id: str,
#     tool_name: str,
#     result: Any,
#     success: bool = True,
#     execution_time: Optional[float] = None,
#     result_type: str = "text",
#     parent_call_id: Optional[str] = None,
#     root_call_id: Optional[str] = None,
#     metadata: Optional[Dict[str, Any]] = None
# ) -> Dict[str, Any]:
#     """
#     Create tool result chunk with rich DisplayConfig metadata using new event structure.
    
#     Args:
#         call_id: Unique call identifier for this tool execution
#         tool_name: Name of the tool
#         result: Tool execution result
#         success: Whether execution was successful
#         execution_time: Total execution time in seconds
#         result_type: Type of result ('text', 'json', 'file', 'data')
#         parent_call_id: Call ID of the entity that invoked this tool
#         root_call_id: Root call identifier
#         metadata: Additional result metadata
#     """
#     # Generate stream ID for this tool (should match the start chunk)
#     stream_id = generate_tool_stream_id(tool_name, call_id)
    
#     result_metadata = metadata or {}
#     result_metadata.update({
#         "tool_name": tool_name,
#         "execution_time": execution_time,
#         "result_type": result_type,
#         "success": success,
#         "completion_time": datetime.utcnow().isoformat()
#     })
    
#     # Create result display config
#     display_config = create_tool_result_display_config(
#         tool_name=tool_name,
#         result_type=result_type,
#         success=success,
#         metadata=result_metadata
#     )
    
#     chunk = create_universal_stage_chunk(
#         stream_id=stream_id,
#         execution_level="standard_tool",
#         call_id=call_id,
#         stage_name=tool_name,
#         stage_phase="end",
#         content_type="result",
#         content_data=result,
#         parent_call_id=parent_call_id,
#         root_call_id=root_call_id,
#         display_config=display_config.to_dict()
#     )
    
#     return chunk.to_dict() 