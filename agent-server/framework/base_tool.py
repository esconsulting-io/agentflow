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
import json
import logging
from collections.abc import Callable, Coroutine
from typing import (
    Any,
    Dict,
    List,
    Optional,
    Type,
    TypeVar,
    get_type_hints,
    Union,
)

from pydantic import BaseModel, create_model, ValidationError, Field

# Import ToolExample and RetryStrategy directly from models where they are now defined
from .models import ToolExample, RetryStrategy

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
        callable_type: str = "tool",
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

    async def __call__(self, **kwargs: Any) -> Any:
        """
        Directly invokes the underlying tool function (async or sync).
        Assumes arguments have been validated by the caller (ToolExecutor).
        Retry logic and context injection should be handled by the caller based
        on this instance's configuration attributes.
        """
        logger.debug(
            f"Executing tool '{self.name}' ({self.callable_type}) with args: {kwargs}"
        )
        try:
            if asyncio.iscoroutinefunction(self.func):
                result = await self.func(**kwargs)
            else:
                # Run synchronous functions in a thread pool to avoid blocking event loop
                loop = asyncio.get_running_loop()
                # Ensure kwargs are passed correctly to the lambda for the executor
                result = await loop.run_in_executor(
                    None, lambda kw=kwargs: self.func(**kw)
                )
            logger.debug(f"Tool '{self.name}' execution finished.")
            return result
        except Exception as e:
            logger.error(
                f"Exception during direct execution of tool '{self.name}': {e}",
                exc_info=True,
            )
            raise  # Re-raise the original exception for the caller to handle

    def __repr__(self) -> str:
        return f"BaseTool(name={self.name}, type={self.callable_type}, schema={self.args_schema.__name__ if self.args_schema else None})"
