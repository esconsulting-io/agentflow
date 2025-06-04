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

from pydantic import BaseModel, create_model, ValidationError, Field

# Import ToolExample and RetryStrategy directly from models where they are now defined
from .models import ToolExample, RetryStrategy, StreamChunk, ChunkType, CallableType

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
        stream: bool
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

        Returns:
            The direct result of the tool if stream=False and the tool returns a single item,
            or an AsyncGenerator yielding dictionaries or StreamChunk objects if stream=True.
        """
        logger.debug(
            f"Executing tool '{self.name}' ({self.callable_type.value if isinstance(self.callable_type, Enum) else self.callable_type}) with args: {args}. Context: conv={conversation_id}, msg={message_id}, agent_call={invoking_agent_call_id}, llm_tool_call={llm_tool_call_id}, stream_hint={stream}"
        )

        tool_kwargs = args.copy()
        try:
            func_signature = inspect.signature(self.func)
            tool_params = func_signature.parameters

            # Inject contextual parameters if the tool function expects them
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
            
            # Execute the actual tool function (sync or async)
            if asyncio.iscoroutinefunction(self.func):
                tool_output = await self.func(**tool_kwargs)
            else:
                loop = asyncio.get_running_loop()
                tool_output = await loop.run_in_executor(
                    None, lambda kw=tool_kwargs: self.func(**kw)
                )
            logger.debug(f"Tool '{self.name}' raw execution finished. Output type: {type(tool_output)}")

            if stream:
                if inspect.isasyncgen(tool_output):
                    logger.debug(f"Tool '{self.name}' returned an async generator as expected for streaming.")
                    return tool_output
                else:
                    logger.debug(f"Tool '{self.name}' returned a single item but streaming was requested. Wrapping it.")
                    async def _single_item_stream_wrapper():
                        # Ensure the single item is wrapped as a content chunk
                        if isinstance(tool_output, StreamChunk):
                            # If it's already a StreamChunk, ensure it's a content type or adapt
                            if tool_output.type == ChunkType.CONTENT:
                                yield tool_output
                            else: # If other type, wrap its content or a representation
                                yield StreamChunk(type=ChunkType.CONTENT, content=str(tool_output.content or tool_output.result or tool_output.error), role=tool_output.role, is_final_chunk=True)
                        elif isinstance(tool_output, dict):
                            yield tool_output # Yield dicts as is, ToolExecutor will wrap them
                        else:
                            yield StreamChunk(type=ChunkType.CONTENT, content=str(tool_output), is_final_chunk=True)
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
            logger.error(
                f"Exception during execution of tool '{self.name}': {e}",
                exc_info=True,
            )
            raise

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
        
        if asyncio.iscoroutinefunction(self.func):
            return await self.func(**kwargs)
        else:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, lambda kw=kwargs: self.func(**kw))

    def __repr__(self) -> str:
        return f"BaseTool(name={self.name}, type={self.callable_type.value if isinstance(self.callable_type, Enum) else self.callable_type}, schema={self.args_schema.__name__ if self.args_schema else None})"
