# """
# Stream Progress Decorator

# Provides @stream_progress decorator for helper functions within tools.
# Automatically converts yields to MessageChunks and streams them to the frontend,
# creating the same rich timeline experience as registered tools.

# Key Features:
# - Works with both sync and async functions
# - Handles any yield type (strings, dicts, objects, MessageChunks)
# - Configurable return behavior
# - Rich progress metadata support
# - Automatic context inheritance

# Usage:
#     @tool
#     def main_tool():
#         @stream_progress
#         def helper():
#             yield "Step 1..."
#             yield "Step 2...", {"icon": "gear"}
#             yield {"data": "result"}
#             return final_value
        
#         result = helper()  # Automatically streams to UI
# """

# import asyncio
# import inspect
# import uuid
# from typing import Any, Dict, List, Optional, Union, Callable, Literal, AsyncGenerator
# from functools import wraps
# from datetime import datetime

# from framework.models.stream_models import MessageChunk
# from framework.models.enums import ChunkStage, ChunkState, ExecutionType
# from framework.streaming.progress import (
#     _tool_execution_context, 
#     progress as create_progress_chunk
# )
# from framework.streaming.enhanced_logger import get_logger

# logger = get_logger()

# # Type definitions for return modes
# ReturnMode = Literal["return_value", "last_yield", "all_yields", "yield_and_return", "first_yield"]


# def stream_progress(
#     func: Optional[Callable] = None,
#     *,
#     return_mode: ReturnMode = "return_value",
#     prefix: Optional[str] = None,
#     icon: Optional[str] = None,
#     nest_under: Optional[str] = None,
#     format_func: Optional[Callable[[str], str]] = None,
#     stream_if: Optional[Callable[[], bool]] = None,
#     throttle_ms: Optional[int] = None
# ):
#     """
#     Decorator that enables streaming for helper functions within tools.
    
#     Args:
#         func: The function to decorate (set automatically)
#         return_mode: How to handle return values
#             - "return_value": Return the function's return statement (default)
#             - "last_yield": Return the last yielded value
#             - "all_yields": Return list of all yielded values
#             - "yield_and_return": Return tuple of (all_yields, return_value)
#             - "first_yield": Return the first yielded value
#         prefix: Optional prefix for all progress messages
#         icon: Default icon for progress messages
#         nest_under: Name to nest progress under in UI
#         format_func: Function to format progress messages
#         stream_if: Condition function - only stream if returns True
#         throttle_ms: Minimum time between progress updates (milliseconds)
    
#     Returns:
#         Decorated function that streams yields as MessageChunks
    
#     Example:
#         @stream_progress
#         def helper():
#             yield "Step 1..."
#             yield "Step 2...", {"step": 2, "total": 3}
#             yield {"intermediate": "data"}
#             return "final_result"
        
#         result = helper()  # Returns "final_result", streams all yields
#     """
    
#     def decorator(func: Callable) -> Callable:
#         @wraps(func)
#         def sync_wrapper(*args, **kwargs):
#             """Handle synchronous functions."""
#             return _execute_streaming_function(
#                 func, args, kwargs, is_async=False,
#                 return_mode=return_mode, prefix=prefix, icon=icon,
#                 nest_under=nest_under, format_func=format_func,
#                 stream_if=stream_if, throttle_ms=throttle_ms
#             )
        
#         @wraps(func)
#         async def async_wrapper(*args, **kwargs):
#             """Handle asynchronous functions."""
#             return await _execute_streaming_function(
#                 func, args, kwargs, is_async=True,
#                 return_mode=return_mode, prefix=prefix, icon=icon,
#                 nest_under=nest_under, format_func=format_func,
#                 stream_if=stream_if, throttle_ms=throttle_ms
#             )
        
#         # Return appropriate wrapper based on function type
#         if inspect.iscoroutinefunction(func):
#             return async_wrapper
#         else:
#             return sync_wrapper
    
#     # Handle both @stream_progress and @stream_progress() syntax
#     if func is None:
#         return decorator
#     else:
#         return decorator(func)


# def _execute_streaming_function(
#     func: Callable,
#     args: tuple,
#     kwargs: dict,
#     is_async: bool,
#     return_mode: ReturnMode,
#     prefix: Optional[str],
#     icon: Optional[str],
#     nest_under: Optional[str],
#     format_func: Optional[Callable[[str], str]],
#     stream_if: Optional[Callable[[], bool]],
#     throttle_ms: Optional[int]
# ) -> Any:
#     """Execute function with streaming support."""
    
#     # Check if we should stream
#     if stream_if and not stream_if():
#         # Execute without streaming
#         if is_async:
#             return func(*args, **kwargs)
#         else:
#             # For sync generator functions, consume and return based on mode
#             result_gen = func(*args, **kwargs)
#             if inspect.isgenerator(result_gen):
#                 yields = list(result_gen)
#                 return _handle_return_mode(yields, None, return_mode)
#             return result_gen
    
#     # Check if we're in a tool execution context
#     context = _tool_execution_context.get()
#     if not context:
#         logger.warning(f"@stream_progress function '{func.__name__}' called outside tool context - executing without streaming")
#         if is_async:
#             return func(*args, **kwargs)
#         else:
#             result_gen = func(*args, **kwargs)
#             if inspect.isgenerator(result_gen):
#                 yields = list(result_gen)
#                 return _handle_return_mode(yields, None, return_mode)
#             return result_gen
    
#     if is_async:
#         return _execute_async_streaming(
#             func, args, kwargs, context, return_mode, prefix, icon,
#             nest_under, format_func, throttle_ms
#         )
#     else:
#         return _execute_sync_streaming(
#             func, args, kwargs, context, return_mode, prefix, icon,
#             nest_under, format_func, throttle_ms
#         )


# def _execute_sync_streaming(
#     func: Callable,
#     args: tuple,
#     kwargs: dict,
#     context: Dict[str, Any],
#     return_mode: ReturnMode,
#     prefix: Optional[str],
#     icon: Optional[str],
#     nest_under: Optional[str],
#     format_func: Optional[Callable[[str], str]],
#     throttle_ms: Optional[int]
# ) -> Any:
#     """Execute synchronous streaming function."""
    
#     # Execute function to get generator
#     result = func(*args, **kwargs)
    
#     # Handle non-generator functions
#     if not inspect.isgenerator(result):
#         return result
    
#     # Stream the generator
#     yielded_values = []
#     last_stream_time = 0
    
#     try:
#         for yielded_item in result:
#             # Handle throttling
#             if throttle_ms:
#                 current_time = datetime.utcnow().timestamp() * 1000
#                 if current_time - last_stream_time < throttle_ms:
#                     yielded_values.append(yielded_item)
#                     continue
#                 last_stream_time = current_time
            
#             # Process and stream the yielded item
#             chunk = _process_yielded_item(
#                 yielded_item, context, func.__name__, prefix, icon,
#                 nest_under, format_func
#             )
            
#             if chunk:
#                 # Stream the chunk (synchronously)
#                 _stream_chunk_sync(chunk, context)
            
#             yielded_values.append(yielded_item)
            
#     except Exception as e:
#         # Handle streaming errors
#         error_chunk = _create_error_chunk(e, context, func.__name__)
#         _stream_chunk_sync(error_chunk, context)
#         raise
    
#     # Handle return value based on mode
#     return _handle_return_mode(yielded_values, None, return_mode)


# async def _execute_async_streaming(
#     func: Callable,
#     args: tuple,
#     kwargs: dict,
#     context: Dict[str, Any],
#     return_mode: ReturnMode,
#     prefix: Optional[str],
#     icon: Optional[str],
#     nest_under: Optional[str],
#     format_func: Optional[Callable[[str], str]],
#     throttle_ms: Optional[int]
# ) -> Any:
#     """Execute asynchronous streaming function."""
    
#     # Execute async function
#     result = await func(*args, **kwargs)
    
#     # Handle non-generator results
#     if not inspect.isasyncgen(result):
#         return result
    
#     # Stream the async generator
#     yielded_values = []
#     last_stream_time = 0
#     return_value = None
    
#     try:
#         async for yielded_item in result:
#             # Handle throttling
#             if throttle_ms:
#                 current_time = datetime.utcnow().timestamp() * 1000
#                 if current_time - last_stream_time < throttle_ms:
#                     yielded_values.append(yielded_item)
#                     continue
#                 last_stream_time = current_time
            
#             # Process and stream the yielded item
#             chunk = _process_yielded_item(
#                 yielded_item, context, func.__name__, prefix, icon,
#                 nest_under, format_func
#             )
            
#             if chunk:
#                 # Stream the chunk (asynchronously)
#                 await _stream_chunk_async(chunk, context)
            
#             yielded_values.append(yielded_item)
            
#     except Exception as e:
#         # Handle streaming errors
#         error_chunk = _create_error_chunk(e, context, func.__name__)
#         await _stream_chunk_async(error_chunk, context)
#         raise
    
#     # Handle return value based on mode
#     return _handle_return_mode(yielded_values, return_value, return_mode)


# def _process_yielded_item(
#     yielded_item: Any,
#     context: Dict[str, Any],
#     func_name: str,
#     prefix: Optional[str],
#     icon: Optional[str],
#     nest_under: Optional[str],
#     format_func: Optional[Callable[[str], str]]
# ) -> Optional[MessageChunk]:
#     """Process a yielded item into a MessageChunk."""
    
#     # If it's already a MessageChunk, pass it through
#     if isinstance(yielded_item, MessageChunk):
#         return yielded_item
    
#     # Handle tuple format: (message, metadata)
#     if isinstance(yielded_item, tuple) and len(yielded_item) == 2:
#         message, metadata = yielded_item
#         if isinstance(message, str) and isinstance(metadata, dict):
#             # Apply formatting and prefixing
#             formatted_message = _format_message(message, prefix, format_func)
            
#             # Merge icon and metadata
#             chunk_kwargs = dict(metadata)
#             if icon:
#                 chunk_kwargs["icon"] = icon
            
#             return create_progress_chunk(formatted_message, **chunk_kwargs)
    
#     # Handle string messages (progress)
#     if isinstance(yielded_item, str):
#         formatted_message = _format_message(yielded_item, prefix, format_func)
#         chunk_kwargs = {}
#         if icon:
#             chunk_kwargs["icon"] = icon
        
#         return create_progress_chunk(formatted_message, **chunk_kwargs)
    
#     # Handle structured data (results) - create result chunks
#     if isinstance(yielded_item, (dict, list)) or hasattr(yielded_item, '__dict__'):
#         return _create_result_chunk(yielded_item, context, func_name)
    
#     # Handle other types as string progress
#     formatted_message = _format_message(str(yielded_item), prefix, format_func)
#     chunk_kwargs = {}
#     if icon:
#         chunk_kwargs["icon"] = icon
    
#     return create_progress_chunk(formatted_message, **chunk_kwargs)


# def _format_message(message: str, prefix: Optional[str], format_func: Optional[Callable[[str], str]]) -> str:
#     """Apply formatting to a progress message."""
#     if format_func:
#         message = format_func(message)
    
#     if prefix:
#         message = f"{prefix} {message}"
    
#     return message


# def _create_result_chunk(data: Any, context: Dict[str, Any], func_name: str) -> MessageChunk:
#     """Create a result chunk for structured data."""
#     return MessageChunk(
#         conversation_id=context["conversation_id"],
#         message_id=context["message_id"],
#         call_id=f"stream_{func_name}_{uuid.uuid4().hex[:8]}",
#         parent_call_id=context["llm_tool_call_id"],
#         root_call_id=context["root_call_id"],
#         call_type=ExecutionType.SUB_TOOL,
#         call_name=func_name,
#         stage=ChunkStage.RESULT,
#         state=ChunkState.ACTIVE,
#         content=data if isinstance(data, dict) else {"result": data},
#         display_config={
#             "component_type": "json",
#             "show_in_timeline": True,
#             "expandable": True
#         },
#         timestamp=datetime.utcnow()
#     )


# def _create_error_chunk(error: Exception, context: Dict[str, Any], func_name: str) -> MessageChunk:
#     """Create an error chunk for streaming errors."""
#     return MessageChunk(
#         conversation_id=context["conversation_id"],
#         message_id=context["message_id"],
#         call_id=f"stream_{func_name}_{uuid.uuid4().hex[:8]}",
#         parent_call_id=context["llm_tool_call_id"],
#         root_call_id=context["root_call_id"],
#         call_type=ExecutionType.SUB_TOOL,
#         call_name=func_name,
#         stage=ChunkStage.PROGRESS,
#         state=ChunkState.ERROR,
#         content={"message": f"Error in {func_name}: {str(error)}", "error_type": type(error).__name__},
#         display_config={
#             "component_type": "tool_progress",
#             "show_in_timeline": True,
#             "treatment": "error"
#         },
#         timestamp=datetime.utcnow()
#     )


# def _stream_chunk_sync(chunk: MessageChunk, context: Dict[str, Any]) -> None:
#     """Stream a chunk synchronously (if possible)."""
#     # For sync functions, we can't easily stream to async handlers
#     # Log the chunk for debugging and let the tool executor handle final streaming
#     logger.debug(f"Sync streaming: {chunk.content.get('message', str(chunk.content))}")


# async def _stream_chunk_async(chunk: MessageChunk, context: Dict[str, Any]) -> None:
#     """Stream a chunk asynchronously."""
#     # Get the tool executor from context and stream
#     tool_executor = context.get("tool_executor")
#     if tool_executor and hasattr(tool_executor, 'stream_handler') and tool_executor.stream_handler:
#         try:
#             await tool_executor.stream_handler(chunk)
#         except Exception as e:
#             logger.error(f"Error streaming chunk: {e}")


# def _handle_return_mode(yielded_values: List[Any], return_value: Any, return_mode: ReturnMode) -> Any:
#     """Handle different return modes for streaming functions."""
    
#     if return_mode == "return_value":
#         return return_value
#     elif return_mode == "last_yield":
#         return yielded_values[-1] if yielded_values else None
#     elif return_mode == "all_yields":
#         return yielded_values
#     elif return_mode == "yield_and_return":
#         return (yielded_values, return_value)
#     elif return_mode == "first_yield":
#         return yielded_values[0] if yielded_values else None
#     else:
#         raise ValueError(f"Unknown return_mode: {return_mode}")


# # Context manager for ad-hoc streaming
# class StreamProgressContext:
#     """Context manager for streaming progress without decorating functions."""
    
#     def __init__(self, name: str, icon: Optional[str] = None):
#         self.name = name
#         self.icon = icon
#         self.context = None
    
#     def __enter__(self):
#         self.context = _tool_execution_context.get()
#         if not self.context:
#             logger.warning(f"StreamProgressContext '{self.name}' used outside tool execution context")
#         return self
    
#     def __exit__(self, exc_type, exc_val, exc_tb):
#         if exc_type:
#             # Stream error if exception occurred
#             if self.context:
#                 error_chunk = _create_error_chunk(exc_val, self.context, self.name)
#                 _stream_chunk_sync(error_chunk, self.context)
    
#     def send(self, message: str, **kwargs):
#         """Send a progress message."""
#         if self.context:
#             chunk_kwargs = dict(kwargs)
#             if self.icon:
#                 chunk_kwargs["icon"] = self.icon
#             chunk = create_progress_chunk(message, **chunk_kwargs)
#             _stream_chunk_sync(chunk, self.context)


# # Convenience functions for direct use
# def send_progress(message: str, **kwargs):
#     """Send a one-off progress message."""
#     context = _tool_execution_context.get()
#     if context:
#         chunk = create_progress_chunk(message, **kwargs)
#         _stream_chunk_sync(chunk, context)
#     else:
#         logger.warning("send_progress() called outside tool execution context")


# # Export context manager constructor
# def stream_context(name: str, icon: Optional[str] = None) -> StreamProgressContext:
#     """Create a streaming context manager."""
#     return StreamProgressContext(name, icon) 