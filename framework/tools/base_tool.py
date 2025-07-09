# """
# agent-server/framework/base_tool.py

# This module defines a standardized interface for tool execution, validation, and streaming.
# It handles both regular tools and sub-agents through the same interface.

# Key Features:
# 1. Tool Definition & Metadata:

# 2. Execution & Streaming:

# 3. Error Handling & Retries:

# Usage:
#     # Regular tool
#     @tool(name="search", description="Search the web")
#     async def search(query: str) -> str:
#         return await web_search(query)

#     # Sub-agent tool
#     @tool(name="research", description="Research a topic", callable_type=ExecutionType.SUB_AGENT)
#     async def research(topic: str) -> AsyncGenerator[Dict, None]:
#         agent = ResearchAgent()
#         async for chunk in agent.run(topic):
#             yield chunk

# Important Notes:
# - Tools can be sync or async functions
# - Tools can yield progress updates using progress() helper
# - Tools that return AsyncGenerator will be streamed by the ToolExecutor
# - Tools receive context (conversation_id, message_id) automatically
# - Tools are executed by ToolExecutor, not directly
# - Sub-agents inherit parent context and handle their own streaming
# """

# import asyncio
# import inspect
# from collections.abc import Callable, Coroutine
# from typing import (
#     Any,
#     Dict,
#     List,
#     Optional,
#     Type,
#     AsyncGenerator,
#     Union,
# )
# from enum import Enum
# import json
# from framework.streaming.enhanced_logger import get_logger

# from pydantic import BaseModel
# from framework.models.core_models import RetryStrategy
# from framework.models.enums import ExecutionType

# logger = get_logger()

# # Default timeout for tool execution (in seconds)
# DEFAULT_TOOL_TIMEOUT = 300  # 5 minutes

# class BaseTool:
#     """
#     Represents a tool available to an agent.

#     Stores metadata including the function, description, schema, configuration
#     (retries, examples, context injection), etc.
#     Provides a callable interface that directly invokes the underlying function.
#     Execution logic (validation, retries, error formatting) is typically handled
#     by higher-level components like ToolExecutor or BaseAgent.
#     """
    
#     def __init__(
#         self,
#         name: str,
#         description: str,
#         func: Callable[..., Any],
#         args_schema: Optional[Type[BaseModel]] = None,
#         tags: Optional[List[str]] = None,
#         group: Optional[str] = None,
#         icon: Optional[str] = None,
#         callable_type: ExecutionType = ExecutionType.TOOL,
#         streams_content: bool = False,
#         max_retries: Optional[int] = None,
#         retry_strategy: Optional[RetryStrategy] = None,
#         retry_delay: Optional[float] = None,
#         backoff_factor: Optional[float] = None,
#         retry_on_exceptions: Optional[List[Type[Exception]]] = None,
#         max_retry_time: Optional[float] = None,
#         examples: Optional[List[Dict[str, Any]]] = None,
#         param_descriptions: Optional[Dict[str, str]] = None,
#         inject_context_on_error: bool = False,
#         timeout: Optional[float] = None,
#     ):
#         self.name = name
#         self.description = description
#         self.func = func
#         self.args_schema = args_schema
#         self.tags = tags or []
#         self.group = group
#         self.icon = icon
#         self.callable_type = callable_type
#         self.streams_content = streams_content
        
#         # Retry configuration
#         self.max_retries = max_retries
#         self.retry_strategy = retry_strategy
#         self.retry_delay = retry_delay
#         self.backoff_factor = backoff_factor
#         self.retry_on_exceptions = retry_on_exceptions or []
#         self.max_retry_time = max_retry_time
        
#         # Enhanced metadata
#         self.examples = examples or []
#         self.param_descriptions = param_descriptions or {}
#         self.inject_context_on_error = inject_context_on_error
        
#         # Execution configuration
#         self.timeout = timeout or DEFAULT_TOOL_TIMEOUT

#         # Store the argument schema
#         if args_schema and not issubclass(args_schema, BaseModel):
#             logger.warning(
#                 f"Invalid args_schema type ({type(args_schema)}) passed for tool '{self.name}'. Expected Pydantic BaseModel subclass. Setting schema to None."
#             )
#             self.args_schema: Optional[Type[BaseModel]] = None
#         else:
#             self.args_schema: Optional[Type[BaseModel]] = args_schema
#             if self.args_schema:
#                 logger.debug(
#                     f"Storing schema '{self.args_schema.__name__}' for tool '{self.name}'."
#                 )
#             else:
#                 logger.debug(f"No args_schema stored for tool '{self.name}'.")

#         # Generate OpenAI-compatible input schema
#         self.input_schema_openai = None
#         if self.args_schema:
#             try:
#                 # Use model_json_schema() for Pydantic V2
#                 self.input_schema_openai = self.args_schema.model_json_schema()
#                 # Clean up common but often unnecessary fields for OpenAI schema
#                 self.input_schema_openai.pop("title", None)
#                 self.input_schema_openai.pop(
#                     "description", None
#                 )  # Tool description is separate

#                 # Ensure properties field exists
#                 if "properties" not in self.input_schema_openai:
#                     self.input_schema_openai["properties"] = {}

#                 # Ensure 'required' field is accurate based on Pydantic model fields
#                 # (Handles fields without defaults or Optional/Union[..., None])
#                 if required_field_names := [
#                     field_name
#                     for field_name, model_field in self.args_schema.model_fields.items()
#                     if model_field.is_required()
#                 ]:
#                     self.input_schema_openai["required"] = required_field_names
#                 elif "required" in self.input_schema_openai:
#                     # Remove empty required list if no fields are actually required
#                     del self.input_schema_openai["required"]

#                 logger.debug(f"Generated OpenAI JSON schema for tool '{self.name}'.")
#             except Exception as e:
#                 logger.error(
#                     f"Failed to generate JSON schema from Pydantic model for tool '{self.name}': {e}",
#                     exc_info=True,
#                 )
#                 self.input_schema_openai = {
#                     "type": "object",
#                     "properties": {},
#                 }  # Fallback
#         else:
#             self.input_schema_openai = {"type": "object", "properties": {}}
#             logger.debug(
#                 f"No args_schema for tool '{self.name}', using empty OpenAI schema."
#             )

#         # Create the function schema for OpenAI tool format
#         self.function_schema = self._create_function_schema()

#     def _create_function_schema(self) -> Dict[str, Any]:
#         """Create a function schema compatible with OpenAI Tools format."""
#         return {
#             "name": self.name,
#             "description": self.description,
#             "parameters": self.input_schema_openai or {"type": "object", "properties": {}},
#         }

#     def get_tool_definition(self) -> Dict[str, Any]:
#         """Return the tool definition in OpenAI function calling format."""
#         return {"type": "function", "function": self.function_schema}

#     def get_examples(self) -> List:
#         """Return examples of using this tool."""
#         return self.examples

#     def call(self, tool_name: str, **kwargs) -> 'BaseTool':
#         """
#         Add a tool call to the chain.
        
#         Args:
#             tool_name: Name of the tool to call
#             **kwargs: Arguments to pass to the tool
            
#         Returns:
#             Self for chaining
#         """
#         return self

#     async def execute(
#         self,
#         args: Dict[str, Any],
#         conversation_id: str,
#         message_id: str,
#         invoking_agent_call_id: str,
#         llm_tool_call_id: str,
#         stream: bool,
#         invoking_agent_name: str,
#         root_call_id: str,
#         call_type: ExecutionType
#     ) -> Union[Any, AsyncGenerator[Union[Dict, Dict], None]]:
#         """
#         Executes the tool. If the tool has chained steps, executes them in sequence.
#         Otherwise, executes the single tool function.
        
#         Args:
#             args: Validated arguments for the tool.
#             conversation_id: Current conversation ID.
#             message_id: Current message ID.
#             invoking_agent_call_id: Call ID of the agent invoking this tool.
#             llm_tool_call_id: LLM's identifier for this tool call.
#             stream: Boolean indicating if a streaming response is preferred
#             invoking_agent_name: Name of the invoking agent.
#             root_call_id: The root call ID of the entire execution trace.
#             call_type: The execution type of the tool.

#         Returns:
#             The direct result of the tool if stream=False and the tool returns a single item,
#             or an AsyncGenerator yielding dictionaries or MessageChunk objects if stream=True.
#         """
#         logger.info(f"BaseTool.execute() started for tool '{self.name}'")

#         tool_kwargs = args.copy()
#         try:
#             logger.info(f"Getting function signature for '{self.name}'")
#             tool_params = inspect.signature(self.func).parameters
#             logger.info(f"Function signature obtained for '{self.name}': {list(tool_params.keys())}")

#             # Inject contextual parameters if the tool function expects them
#             logger.info(f"Starting context injection for '{self.name}'")
            
#             # Check if function has **kwargs parameter to receive context
#             has_kwargs = any(param.kind == param.VAR_KEYWORD for param in tool_params.values())
            
#             # Always inject framework context if the tool has **kwargs
#             if has_kwargs:
#                 # Inject all framework context into kwargs
#                 framework_context = {
#                     "conversation_id": conversation_id,
#                     "message_id": message_id,
#                     "invoking_agent_call_id": invoking_agent_call_id,
#                     "llm_tool_call_id": llm_tool_call_id,
#                     "stream": stream,
#                     "invoking_agent_name": invoking_agent_name,
#                     "root_call_id": root_call_id,
#                     "call_type": call_type,
#                     # Additional execution context for progress tracking
#                     "call_id": invoking_agent_call_id,
#                     "execution_name": self.name,
#                     "tool_name": self.name
#                 }
#                 tool_kwargs.update(framework_context)
#                 logger.debug(f"Injected framework context into **kwargs for tool '{self.name}'")
#             else:
#                 # Original explicit parameter injection for tools with explicit parameters
#                 if "conversation_id" in tool_params:
#                     tool_kwargs["conversation_id"] = conversation_id
#                 if "message_id" in tool_params:
#                     tool_kwargs["message_id"] = message_id
#                 if "invoking_agent_call_id" in tool_params:
#                     tool_kwargs["invoking_agent_call_id"] = invoking_agent_call_id
#                 if "llm_tool_call_id" in tool_params:
#                     tool_kwargs["llm_tool_call_id"] = llm_tool_call_id
#                 if "stream" in tool_params:
#                     tool_kwargs["stream"] = stream
#                 if "invoking_agent_name" in tool_params:
#                     tool_kwargs["invoking_agent_name"] = invoking_agent_name
            
#             # Execute the actual tool function (sync or async)
#             if inspect.isasyncgenfunction(self.func):
#                 # For async generator functions, we return the generator object itself.
#                 # The ToolExecutor is responsible for iterating over it.
#                 logger.info(f"Returning async generator from function '{self.name}'...")
#                 return self.func(**tool_kwargs)

#             elif asyncio.iscoroutinefunction(self.func):
#                 # For regular async functions, await the call
#                 tool_output = await self.func(**tool_kwargs)
#             else:
#                 # For sync functions, run in executor
#                 tool_output = await asyncio.get_running_loop().run_in_executor(
#                     None, lambda kw=tool_kwargs: self.func(**kw)
#                 )
#             logger.info(f"Tool function execution completed for '{self.name}'. Processing output...")

#             if stream:
#                 if inspect.isasyncgen(tool_output):
#                     logger.debug(f"Tool '{self.name}' returned an async generator. Returning it directly.")
#                     # This path should now be less common due to the explicit handling above,
#                     # but we keep it for safety. The 'yield from' is preferred.
#                     return tool_output
#                 else:
#                     logger.debug(f"Tool '{self.name}' returned a single item but streaming was requested. Wrapping it.")
#                     async def _single_item_stream_wrapper():
#                         # This local function wraps a single, non-generator result into an
#                         # async generator that yields a single dict. This ensures
#                         # that both streaming and non-streaming tools can be consumed
#                         # with a consistent `async for` loop by the ToolExecutor.
                        
#                         # For now, just yield the result as a dict - ToolExecutor will handle
#                         # wrapping it in proper chunk format
                        
#                         if isinstance(tool_output, dict):
#                             yield tool_output
#                         else:
#                             yield {"result": tool_output}
                    
#                     # Return the created generator object
#                     return _single_item_stream_wrapper()

#             else: # stream == False
#                 if inspect.isasyncgen(tool_output):
#                     logger.debug(f"Tool '{self.name}' returned an async generator, but non-streaming was requested. Consuming and aggregating content.")
#                     aggregated_content = []
#                     async for item in tool_output:
#                         if isinstance(item, dict) and item.get("result"):
#                             aggregated_content.append(item.get("result"))
#                         # Optionally handle other chunk types or raw strings if tools might yield them differently
#                     return "".join(aggregated_content) if aggregated_content else tool_output
#                 else:
#                     logger.debug(f"Tool '{self.name}' returned a single item as expected for non-streaming.")
#                     return tool_output

#         except Exception as e:
#             logger.error(
#                 f"Exception during execution of tool '{self.name}': {e}",
#                 exc_info=True,
#             )
#             raise

#     def __repr__(self) -> str:
#         return f"BaseTool(name={self.name}, type={self.callable_type.value if isinstance(self.callable_type, Enum) else self.callable_type}, schema={self.args_schema.__name__ if self.args_schema else None})"
