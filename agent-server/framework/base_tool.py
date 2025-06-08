"""
agent-server/framework/base_tool.py

This module defines the BaseTool class, which encapsulates a function
to be used as a tool by an agent. It standardizes the representation of tools,
making them discoverable and executable within the agent framework.

The BaseTool class is responsible for:

1.  Metadata Storage: Holding essential information about the tool, including:
    - The actual callable function (`func`).
    - A unique `name` and a human-readable `description`.
    - An optional Pydantic `args_schema` for input validation and generating
      OpenAI-compatible schemas.
    - `param_descriptions` extracted or provided for arguments.
    - `examples` illustrating tool usage.
    - Categorization metadata like `tags`, `group`, and `icon`.
    - `callable_type` (e.g., "tool", "sub_agent") to indicate its nature.

2.  Configuration Storage: Storing operational configurations such as:
    - Retry behavior: `max_retries`, `retry_strategy`, `retry_delay`,
      `backoff_factor`, `retry_on_exceptions`, and `max_retry_time`.
    - `inject_context_on_error` flag for error handling.

3.  Schema Generation:
    - Dynamically generating an `input_schema_openai` (JSON schema) from the
      `args_schema` for compatibility with OpenAI's function/tool calling.
    - Creating a complete `function_schema` that includes the name, description,
      and parameters in the format expected by OpenAI.

4.  Callable Interface:
    - Implementing the `__call__` method, allowing an instance of BaseTool
      to be invoked directly. This call executes the underlying tool function.
    - Note: Argument validation, retry logic, and detailed error handling
      during execution are typically managed by higher-level components
      (e.g., BaseAgent, ConversationManager, or a dedicated ToolExecutor)
      which use the metadata and configuration stored in the BaseTool instance.

Instances of BaseTool are typically created and registered with an agent's
ToolManager, often via the `@tool` decorator, which facilitates the collection
of metadata and instantiation of the BaseTool object.
"""

import asyncio
import inspect
import logging
from collections.abc import Callable, Coroutine
from typing import (
    Any,
    Dict,
    List,
    Optional,
    Type,
    AsyncGenerator,
    Union,
)
from enum import Enum
import json

from pydantic import BaseModel, create_model, ValidationError, Field

# Import ToolExample and RetryStrategy directly from models where they are now defined
from .models import ToolExample, RetryStrategy, StreamChunk, ChunkType, CallableType, ExecutionLevel, MessageRole

logger = logging.getLogger(__name__)


class BaseTool:
    """
    Represents a tool available to an agent.

    Stores metadata including the function, description, schema, configuration
    (retries, examples, context injection), etc.
    Provides a callable interface that directly invokes the underlying function.
    Execution logic (validation, retries, error formatting) is typically handled
    by higher-level components like ToolExecutor or BaseAgent.
    """
    
    def __init__(
        self, 
        func: Callable[..., Coroutine[Any, Any, Any] | Any],
        name: str, 
        description: str,
        args_schema: Optional[Type[BaseModel]] = None,
        tags: Optional[List[str]] = None,
        group: Optional[str] = None,
        icon: Optional[str] = None,
        callable_type: CallableType = CallableType.TOOL,
        # --- Updated Configuration Parameters ---
        param_descriptions: Optional[Dict[str, str]] = None,
        max_retries: Optional[int] = None,
        retry_strategy: Optional[RetryStrategy] = None,
        retry_delay: Optional[float] = None, 
        backoff_factor: Optional[float] = None,
        retry_on_exceptions: Optional[List[Type[Exception]]] = None,
        max_retry_time: Optional[float] = None,
        examples: Optional[List[ToolExample]] = None,
        inject_context_on_error: bool = False,
    ):
        if not callable(func):
            raise TypeError(f"Function {func} is not callable.")

        self.func = func
        self.name = name or func.__name__
        self.description = description
        self.tags = tags or []
        self.group = group
        self.icon = icon
        self.callable_type = callable_type
        self.param_descriptions = param_descriptions or {}

        # Store retry configuration
        self.max_retries = max_retries
        self.retry_strategy = retry_strategy
        self.retry_delay = retry_delay
        self.backoff_factor = backoff_factor
        self.retry_on_exceptions = retry_on_exceptions
        self.max_retry_time = max_retry_time

        # Store examples (already validated if coming from decorator)
        self.examples = examples or []

        # Store context injection flag
        self.inject_context_on_error = inject_context_on_error

        # Store the argument schema
        if args_schema and not issubclass(args_schema, BaseModel):
            logger.warning(
                f"Invalid args_schema type ({type(args_schema)}) passed for tool '{self.name}'. Expected Pydantic BaseModel subclass. Setting schema to None."
            )
            self.args_schema: Optional[Type[BaseModel]] = None
        else:
            self.args_schema: Optional[Type[BaseModel]] = args_schema
            if self.args_schema:
                logger.debug(
                    f"Storing schema '{self.args_schema.__name__}' for tool '{self.name}'."
                )
            else:
                logger.debug(f"No args_schema stored for tool '{self.name}'.")

        # Generate OpenAI-compatible input schema
        self.input_schema_openai = None
        if self.args_schema:
            try:
                # Use model_json_schema() for Pydantic V2
                self.input_schema_openai = self.args_schema.model_json_schema()
                # Clean up common but often unnecessary fields for OpenAI schema
                self.input_schema_openai.pop("title", None)
                self.input_schema_openai.pop(
                    "description", None
                )  # Tool description is separate

                # Ensure properties field exists
                if "properties" not in self.input_schema_openai:
                    self.input_schema_openai["properties"] = {}

                # Ensure 'required' field is accurate based on Pydantic model fields
                # (Handles fields without defaults or Optional/Union[..., None])
                required_fields = [
                    field_name
                    for field_name, model_field in self.args_schema.model_fields.items()
                    if model_field.is_required()
                ]
                if required_fields:
                    self.input_schema_openai["required"] = required_fields
                elif "required" in self.input_schema_openai:
                    # Remove empty required list if no fields are actually required
                    del self.input_schema_openai["required"]

                logger.debug(f"Generated OpenAI JSON schema for tool '{self.name}'.")
            except Exception as e:
                logger.error(
                    f"Failed to generate JSON schema from Pydantic model for tool '{self.name}': {e}",
                    exc_info=True,
                )
                self.input_schema_openai = {
                    "type": "object",
                    "properties": {},
                }  # Fallback
        else:
            self.input_schema_openai = {"type": "object", "properties": {}}
            logger.debug(
                f"No args_schema for tool '{self.name}', using empty OpenAI schema."
            )

        # Create the function schema for OpenAI tool format
        self.function_schema = self._create_function_schema()

    def _create_function_schema(self) -> Dict[str, Any]:
        """Create a function schema compatible with OpenAI Tools format."""
        parameters_schema = self.input_schema_openai or {
            "type": "object",
            "properties": {},
        }
        return {
            "name": self.name,
            "description": self.description,
            "parameters": parameters_schema,
        }

    def get_tool_definition(self) -> Dict[str, Any]:
        """Return the tool definition in OpenAI function calling format."""
        return {"type": "function", "function": self.function_schema}

    def get_examples(self) -> List[ToolExample]:
        """Return examples of using this tool."""
        return self.examples

    async def execute(
        self,
        args: Dict[str, Any],
        conversation_id: str,
        message_id: str,
        invoking_agent_call_id: str,
        llm_tool_call_id: str,
        stream: bool,
        invoking_agent_name: str,
        root_call_id: str,
        execution_level: ExecutionLevel
    ) -> Union[Any, AsyncGenerator[Union[Dict, StreamChunk], None]]:
        """
        Executes the underlying tool function, managing context injection and adapting output for streaming.
        
        Args:
            args: Validated arguments for the tool.
            conversation_id: Current conversation ID.
            message_id: Current message ID.
            invoking_agent_call_id: Call ID of the agent invoking this tool.
            llm_tool_call_id: LLM's identifier for this tool call.
            stream: Boolean indicating if a streaming response is preferred
            invoking_agent_name: Name of the invoking agent.
            root_call_id: The root call ID of the entire execution trace.
            execution_level: The execution level of the tool.

        Returns:
            The direct result of the tool if stream=False and the tool returns a single item,
            or an AsyncGenerator yielding dictionaries or StreamChunk objects if stream=True.
        """
        print(f"🚨 ABSOLUTE FIRST LINE: BaseTool.execute() for '{self.name}'")
        print(f"🚨 LINE 2: About to call logger.info")
        logger.info(f"🔧 BaseTool.execute() STARTED for tool '{self.name}'")
        print(f"🚨 LINE 3: logger.info completed successfully")
        print(f"🚨 LINE 4: About to call logger.debug")
        logger.debug(
            f"Executing tool '{self.name}' ({self.callable_type.value if isinstance(self.callable_type, Enum) else self.callable_type}) with args: {args}. Context: conv={conversation_id}, msg={message_id}, agent_call={invoking_agent_call_id}, llm_tool_call={llm_tool_call_id}, stream_hint={stream}"
        )
        print(f"🚨 LINE 5: logger.debug completed, about to copy args")

        tool_kwargs = args.copy()
        print(f"🚨 LINE 6: args.copy() completed")
        logger.info(f"🔧 Setting up tool_kwargs for '{self.name}'")
        print(f"🚨 LINE 7: About to try block")
        try:
            print(f"🚨 LINE 8: INSIDE TRY BLOCK!")
            logger.info(f"🔧 Getting function signature for '{self.name}'")
            func_signature = inspect.signature(self.func)
            tool_params = func_signature.parameters
            logger.info(f"🔧 Function signature obtained for '{self.name}': {list(tool_params.keys())}")

            # Inject contextual parameters if the tool function expects them
            logger.info(f"🔧 Starting context injection for '{self.name}'")
            if "conversation_id" in tool_params:
                tool_kwargs["conversation_id"] = conversation_id
            if "message_id" in tool_params:
                tool_kwargs["message_id"] = message_id
            if "invoking_agent_call_id" in tool_params:
                tool_kwargs["invoking_agent_call_id"] = invoking_agent_call_id
            if "llm_tool_call_id" in tool_params:
                tool_kwargs["llm_tool_call_id"] = llm_tool_call_id
            if "stream" in tool_params:
                tool_kwargs["stream"] = stream
            if "invoking_agent_name" in tool_params:
                tool_kwargs["invoking_agent_name"] = invoking_agent_name
            
            logger.info(f"🔧 Context injection complete for '{self.name}'. Final kwargs keys: {list(tool_kwargs.keys())}")
            
            # Execute the actual tool function (sync or async)
            logger.info(f"🔧 About to call tool function '{self.name}'. Function type check...")
            logger.info(f"🔧 inspect.isasyncgenfunction(self.func): {inspect.isasyncgenfunction(self.func)}")
            logger.info(f"🔧 asyncio.iscoroutinefunction(self.func): {asyncio.iscoroutinefunction(self.func)}")
            if inspect.isasyncgenfunction(self.func):
                # For async generator functions, we return the generator object itself.
                # The ToolExecutor is responsible for iterating over it.
                logger.info(f"🔧 Returning async generator from function '{self.name}'...")
                return self.func(**tool_kwargs)

            elif asyncio.iscoroutinefunction(self.func):
                # For regular async functions, await the call
                logger.info(f"🔧 AWAITING regular async function '{self.name}'...")
                tool_output = await self.func(**tool_kwargs)
                logger.info(f"🔧 ✅ Regular async function '{self.name}' completed successfully")
            else:
                # For sync functions, run in executor
                logger.info(f"🔧 RUNNING sync function '{self.name}' in executor...")
                loop = asyncio.get_running_loop()
                tool_output = await loop.run_in_executor(
                    None, lambda kw=tool_kwargs: self.func(**kw)
                )
                logger.info(f"🔧 ✅ Sync function '{self.name}' completed successfully")
            logger.debug(f"Tool '{self.name}' raw execution finished. Output type: {type(tool_output)}")
            logger.info(f"🔧 ✅ Tool function execution completed for '{self.name}'. Processing output...")

            if stream:
                logger.info(f"🔧 Stream=True requested for '{self.name}'. Checking output type...")
                if inspect.isasyncgen(tool_output):
                    logger.debug(f"Tool '{self.name}' returned an async generator. Returning it directly.")
                    # This path should now be less common due to the explicit handling above,
                    # but we keep it for safety. The 'yield from' is preferred.
                    return tool_output
                else:
                    logger.debug(f"Tool '{self.name}' returned a single item but streaming was requested. Wrapping it.")
                    async def _single_item_stream_wrapper():
                        # This local function wraps a single, non-generator result into an
                        # async generator that yields a single StreamChunk. This ensures
                        # that both streaming and non-streaming tools can be consumed
                        # with a consistent `async for` loop by the ToolExecutor.
                        
                        # The full execution context is passed to the StreamChunk constructor
                        # to ensure that all chunks, whether from native streaming tools or
                        # simple tools, have the necessary metadata for the frontend.
                        
                        chunk_kwargs = {
                            "conversation_id": conversation_id,
                            "message_id": message_id,
                            "agent_name": invoking_agent_name,
                            "execution_level": execution_level,
                            "call_id": invoking_agent_call_id,
                            "root_call_id": root_call_id,
                            "tool_call_id": llm_tool_call_id,
                            "tool_name": self.name,
                            "role": MessageRole.TOOL,
                            "is_final_chunk": True
                        }

                        if isinstance(tool_output, StreamChunk):
                            # If the tool weirdly returns a single StreamChunk, we ensure it has the right context
                            # and yield it. We will update its context with the definitive one from execute().
                            for key, value in chunk_kwargs.items():
                                if getattr(tool_output, key) is None:
                                    setattr(tool_output, key, value)
                            yield tool_output
                        elif isinstance(tool_output, dict):
                            yield StreamChunk(type=ChunkType.CONTENT, content=json.dumps(tool_output), **chunk_kwargs)
                        else:
                            yield StreamChunk(type=ChunkType.CONTENT, content=str(tool_output), **chunk_kwargs)
                    
                    # Return the created generator object
                    return _single_item_stream_wrapper()

            else: # stream == False
                if inspect.isasyncgen(tool_output):
                    logger.debug(f"Tool '{self.name}' returned an async generator, but non-streaming was requested. Consuming and aggregating content.")
                    aggregated_content = []
                    async for item in tool_output:
                        if isinstance(item, StreamChunk) and item.type == ChunkType.CONTENT and item.content:
                            aggregated_content.append(item.content)
                        elif isinstance(item, dict) and item.get("type") == ChunkType.CONTENT.value and item.get("content"):
                            aggregated_content.append(item["content"])
                        # Optionally handle other chunk types or raw strings if tools might yield them differently
                    return "".join(aggregated_content)
                else:
                    logger.debug(f"Tool '{self.name}' returned a single item as expected for non-streaming.")
                    return tool_output

        except Exception as e:
            print(f"🚨 EXCEPTION CAUGHT in execute() for '{self.name}': {e}")
            logger.error(
                f"Exception during execution of tool '{self.name}': {e}",
                exc_info=True,
            )
            raise
        
        print(f"🚨 END OF EXECUTE METHOD for '{self.name}' - this should not be reached normally")

    async def __call__(self, **kwargs: Any) -> Any:
        """
        DEPRECATED: Use execute() instead for standardized tool invocation with context.
        Directly invokes the underlying tool function (async or sync).
        Assumes arguments have been validated by the caller (ToolExecutor).
        Retry logic and context injection should be handled by the caller based
        on this instance's configuration attributes.
        """
        logger.warning(f"Tool '{self.name}' was called via __call__ (deprecated). Use execute() instead.")
        args_for_func = {k: v for k, v in kwargs.items() if k not in ['conversation_id', 'message_id', 'invoking_agent_call_id', 'llm_tool_call_id', 'stream']}
        
        # Handle different function types properly
        if inspect.isasyncgenfunction(self.func):
            # For async generator functions, call but don't await
            return self.func(**kwargs)
        elif asyncio.iscoroutinefunction(self.func):
            # For regular async functions, await the call
            return await self.func(**kwargs)
        else:
            # For sync functions, run in executor
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, lambda kw=kwargs: self.func(**kw))

    def __repr__(self) -> str:
        return f"BaseTool(name={self.name}, type={self.callable_type.value if isinstance(self.callable_type, Enum) else self.callable_type}, schema={self.args_schema.__name__ if self.args_schema else None})"
