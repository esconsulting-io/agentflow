import asyncio
import inspect
import json
import logging
import sys
import time
from datetime import datetime
from functools import wraps
from typing import Any, Callable, Dict, List, Optional, Type, TypeVar, get_type_hints
import traceback

import pydantic
from pydantic import BaseModel, create_model, ValidationError

from .decorators import RetryStrategy

# Import from error_handling
from error_handling import ToolError

logger = logging.getLogger(__name__)

class BaseTool:
    """
    Base class for all tools. Wraps a Python function to provide:
    - Input validation via Pydantic model generation
    - Retry logic
    - Structured error handling
    - Metadata storage
    """
    
    def __init__(
        self, 
        func: Callable, 
        name: str, 
        description: str,
        tags: Optional[List[str]] = None,
        group: Optional[str] = None,
        max_retries: Optional[int] = None,
        retry_strategy: Optional[RetryStrategy] = None,
        retry_delay: Optional[float] = None, 
        backoff_factor: Optional[float] = None,
        retry_on_exceptions: Optional[List[Type[Exception]]] = None,
        max_retry_time: Optional[float] = None,
        examples: Optional[List[Dict[str, Any]]] = None,
        param_descriptions: Optional[Dict[str, str]] = None,
    ):
        """
        Initialize a BaseTool with a function and metadata.
        
        Args:
            func: The callable to wrap as a tool
            name: The name of the tool
            description: A description of what the tool does
            tags: Optional tags for categorizing this tool
            group: Optional group name for this tool  
            max_retries: Maximum number of retry attempts (default: 1)
            retry_strategy: Strategy to use for retries (simple, exponential_backoff, etc.)
            retry_delay: Initial delay between retries in seconds (default: 0.5)
            backoff_factor: Multiplier for increasing delay with each retry (default: 2.0)
            retry_on_exceptions: List of exception types that should trigger retries
            max_retry_time: Maximum total time to spend on retries in seconds
            examples: List of example input/output pairs for the tool
            param_descriptions: Dictionary mapping parameter names to descriptions
        """
        # Validate the function is callable
        if not callable(func):
            raise TypeError(f"Function {func} is not callable.")

        # Store function and metadata
        self.func = func
        self.name = name
        self.description = description
        self.tags = tags or []
        self.group = group
        
        # Set retry configuration with defaults
        self.max_retries = 1 if max_retries is None else max_retries
        self.retry_strategy = retry_strategy or RetryStrategy.SIMPLE
        self.retry_delay = 0.5 if retry_delay is None else retry_delay
        self.backoff_factor = 2.0 if backoff_factor is None else backoff_factor
        self.retry_on_exceptions = retry_on_exceptions or [Exception]
        self.max_retry_time = max_retry_time  # None means no time limit
        
        # Store examples and parameter descriptions
        self.examples = examples or []
        self.param_descriptions = param_descriptions or {}
        
        # Is function async?
        self.is_async = asyncio.iscoroutinefunction(func)
        
        # Generate Pydantic model from the function signature
        self.input_model = self._create_input_model()
        self.input_schema = self.input_model.model_json_schema()
        
        # Create function schema for OpenAI function calling format
        self.function_schema = self._create_function_schema()

    def _create_input_model(self) -> Type[BaseModel]:
        """Generate a Pydantic model from the function signature."""
        sig = inspect.signature(self.func)
        type_hints = get_type_hints(self.func)
        
        # Build field definitions for the model
        fields = {}
        for param_name, param in sig.parameters.items():
            # Skip self parameter for methods
            if param_name == 'self':
                continue
                
            # Get type annotation if available
            annotation = type_hints.get(param_name, Any)
            
            # Check for default value
            has_default = param.default is not inspect.Parameter.empty
            default = param.default if has_default else ... # ... means required in Pydantic
            
            # Add field definition
            fields[param_name] = (annotation, default)
        
        # Create and return model class
        model_name = f"{self.name.title().replace('_', '')}Input"
        return create_model(model_name, **fields)

    def _create_function_schema(self) -> Dict[str, Any]:
        """Create a function schema compatible with OpenAI function calling format."""
        # Get the pydantic model schema
        schema = self.input_schema
        
        # Create function definition
        function_def = {
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            }
        }
        
        # Add properties from schema
        if "properties" in schema:
            for prop_name, prop_def in schema["properties"].items():
                # If we have a custom description for this parameter, use it
                if prop_name in self.param_descriptions:
                    prop_def["description"] = self.param_descriptions[prop_name]
                
                # Ensure 'type' field exists for complex objects
                if "$ref" in prop_def and "type" not in prop_def:
                    # If there's a reference but no type, set type to object
                    prop_def["type"] = "object"
                    
                # For array types, ensure items have type
                if prop_def.get("type") == "array" and "items" in prop_def and "$ref" in prop_def["items"] and "type" not in prop_def["items"]:
                    prop_def["items"]["type"] = "object"
                
                function_def["parameters"]["properties"][prop_name] = prop_def
                
        # Add required fields
        if "required" in schema:
            function_def["parameters"]["required"] = schema["required"]
            
        return function_def
    
    def _should_retry(self, exception: Exception, attempt: int, start_time: float) -> bool:
        """
        Determine if a retry should be attempted based on the retry strategy and configuration.
        
        Args:
            exception: The exception that was raised
            attempt: The current attempt number (0-based)
            start_time: The time the first attempt was made
            
        Returns:
            bool: True if another retry should be attempted, False otherwise
        """
        # Check if we've reached the maximum number of retries
        if attempt >= self.max_retries:
            return False
            
        # Check if we've exceeded the maximum retry time
        if self.max_retry_time is not None:
            elapsed = time.time() - start_time
            if elapsed >= self.max_retry_time:
                return False
                
        # Check if the exception is one we should retry on
        should_retry = False
        for retry_exception in self.retry_on_exceptions:
            if isinstance(exception, retry_exception):
                should_retry = True
                break
                
        # Conditional strategy can override based on exception specifics
        if self.retry_strategy == RetryStrategy.CONDITIONAL:
            # Additional conditional logic could be implemented here
            # For now, we just check if the exception is in retry_on_exceptions
            pass
            
        return should_retry
    
    def _get_retry_delay(self, attempt: int) -> float:
        """
        Calculate the delay before the next retry based on the retry strategy.
        
        Args:
            attempt: The current attempt number (0-based)
            
        Returns:
            float: The delay in seconds before the next retry
        """
        if self.retry_strategy == RetryStrategy.NONE:
            return 0.0
            
        elif self.retry_strategy == RetryStrategy.SIMPLE:
            return self.retry_delay
            
        elif self.retry_strategy == RetryStrategy.EXPONENTIAL_BACKOFF:
            # Exponential backoff with jitter
            delay = self.retry_delay * (self.backoff_factor ** attempt)
            # Add jitter (random value between 0 and 20% of delay)
            jitter = delay * 0.2 * (time.time() % 1)
            return delay + jitter
            
        elif self.retry_strategy == RetryStrategy.CONDITIONAL:
            # For conditional, we default to exponential backoff
            delay = self.retry_delay * (self.backoff_factor ** attempt)
            jitter = delay * 0.2 * (time.time() % 1)
            return delay + jitter
            
        # Default is simple retry
        return self.retry_delay

    def _handle_error(self, error: Exception, **kwargs) -> ToolError:
        """
        Convert an exception to a ToolError with context.
        This method can be overridden by subclasses to customize error handling.
        
        Args:
            error: The exception that was raised
            **kwargs: Additional arguments to include in the error context
            
        Returns:
            ToolError: A structured error response
        """
        # Get stack trace for the error
        stack_trace = traceback.format_exception(type(error), error, error.__traceback__)
        
        # Use "EXECUTION" as the standard error type for execution errors
        error_type = "EXECUTION"
        
        # Create the ToolError
        return ToolError(
            tool_name=self.name,
            error_type=error_type,
            message=str(error),
            inputs=kwargs.get("inputs", {}),
            is_retryable=False,
            context={
                "attempts": kwargs.get("attempts", 0),
                "stack_trace": stack_trace,
                "time": datetime.now().isoformat(),
            }
        )
        
    async def _execute_with_retry(self, **kwargs) -> Any:
        """
        Execute the tool function with retry logic.
        
        Args:
            **kwargs: Arguments to pass to the function
            
        Returns:
            Any: The result of the function call
            
        Raises:
            ToolError: If all retry attempts fail
        """
        attempt = 0
        start_time = time.time()
        last_error = None
        
        while True:
            try:
                # Execute the function
                if self.is_async:
                    result = await self.func(**kwargs)
                else:
                    result = self.func(**kwargs)
                return result
                
            except Exception as e:
                last_error = e
                attempt += 1
                
                # Log the error
                logger.warning(
                    f"Tool '{self.name}' failed on attempt {attempt}: {e}"
                )
                
                # Check if we should retry
                if self._should_retry(e, attempt, start_time):
                    # Calculate delay for next retry
                    delay = self._get_retry_delay(attempt)
                    
                    # Log the retry attempt
                    logger.info(
                        f"Retrying tool '{self.name}' in {delay:.2f}s (attempt {attempt+1}/{self.max_retries})"
                    )
                    
                    # Wait before retrying
                    await asyncio.sleep(delay)
                    continue
                    
                # If we shouldn't retry, return a ToolError
                return self._handle_error(e, inputs=kwargs, attempts=attempt)
    
    async def execute(self, **kwargs) -> Any:
        """
        Execute the tool with input validation and retry logic.
        
        Args:
            **kwargs: Arguments to pass to the function
            
        Returns:
            Any: The result of the function call
            
        Raises:
            ToolError: If validation fails or all retry attempts fail
        """
        # Validate inputs using the Pydantic model
        try:
            # Create model instance to validate inputs
            validated_inputs = self.input_model(**kwargs)
            # Convert to dict for passing to the function
            validated_dict = validated_inputs.model_dump()
            logger.debug(f"Validated inputs for '{self.name}': {validated_dict}")
        except ValidationError as e:
            # Return ToolError with validation details
            return self._handle_error(
                e, 
                inputs=kwargs, 
                validation_errors=e.errors()
            )
            
        # Execute with retry logic
        return await self._execute_with_retry(**validated_dict)
        
    def get_tool_definition(self) -> Dict[str, Any]:
        """
        Return the tool definition in OpenAI function calling format.
        
        Returns:
            Dict[str, Any]: Tool definition compatible with OpenAI, including the 'type'.
        """
        # Wrap the existing function schema with the required 'type' field
        return {
            "type": "function",
            "function": self.function_schema
        }
        
    def get_tool_response_schema(self) -> Dict[str, Any]:
        """
        Return the tool schema in OpenAI function calling format.
        
        Returns:
            Dict[str, Any]: Tool schema compatible with OpenAI, including the 'type'.
        """
        # Wrap the existing function schema with the required 'type' field
        return {
            "type": "function",
            "function": self.function_schema
        }
        
    def get_examples(self) -> List[Dict[str, Any]]:
        """
        Return examples of using this tool.
        
        Returns:
            List[Dict[str, Any]]: List of example input/output pairs
        """
        return self.examples

    async def __call__(self, **kwargs) -> Any:
        """
        Make the tool directly callable, executing the underlying function.
        
        Args:
            **kwargs: Arguments to pass to the function
            
        Returns:
            Any: The result of the function call
        """
        return await self.execute(**kwargs)
        
    # --- Helper methods for execution --- 