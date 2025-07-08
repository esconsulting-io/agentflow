"""
Tool Framework

This module provides a Tool class that inherits from Executable with tool-specific
functionality for function wrapping, schema generation, and OpenAI integration.
"""

import json
import inspect
from typing import Any, Dict, List, Optional, Callable, AsyncIterator, Type, get_type_hints

from pydantic import BaseModel, Field, create_model

from ..models.executable import Executable, Event, ExecutionContext
from ..models.enums import ExecutionType, RetryStrategy
from ..streaming.enhanced_logger import get_logger
from ..utils.schema_utils import create_enhanced_pydantic_model_from_signature
from ..llm.retry_manager import RetryManager

logger = get_logger()


class Tool(Executable):
    """
    Tool class that wraps functions for execution with schema generation and OpenAI integration.
    
    This class provides tool-specific functionality:
    - Function wrapping and execution
    - Enhanced schema generation with rich type information
    - OpenAI function calling format
    - Tool registration with agents
    - Parameter validation and parsing
    - Retry logic and error handling
    """
    
    # Default icon for all tools
    _default_icon = "beaker"
    
    def __init__(
        self,
        name: str,
        description: str,
        func: Callable[..., Any],
        tags: Optional[List[str]] = None,
        group: Optional[str] = None,
        examples: Optional[List[Dict[str, Any]]] = None,
        param_descriptions: Optional[Dict[str, str]] = None,
        # Retry configuration
        retry_strategy: Optional[RetryStrategy] = None,
        max_retries: Optional[int] = None,
        retry_delay: Optional[float] = None,
        backoff_factor: Optional[float] = None,
        retry_on_exceptions: Optional[List[Type[Exception]]] = None,
        max_retry_time: Optional[float] = None,
        **kwargs
    ):
        """
        Initialize a Tool with a function to wrap.
        
        Args:
            name: Tool name
            description: Tool description  
            func: Function to wrap (sync or async)
            tags: Tags for categorization
            group: Group for organization
            examples: Usage examples
            param_descriptions: Parameter descriptions for schema generation
            retry_strategy: Retry strategy (NONE, FIXED, EXPONENTIAL)
            max_retries: Maximum number of retry attempts
            retry_delay: Initial delay between retries in seconds
            backoff_factor: Multiplier for exponential backoff
            retry_on_exceptions: Specific exceptions that trigger retries
            max_retry_time: Maximum total time to spend retrying
            **kwargs: Additional arguments passed to Executable
        """
        # Initialize Executable with shared functionality
        super().__init__(
            name=name,
            description=description,
            **kwargs
        )
        
        # Tool-specific attributes
        self.func = func
        self.tags = tags or []
        self.group = group
        self.examples = examples or []
        self.param_descriptions = param_descriptions or {}
        
        # Retry configuration
        self.retry_strategy = retry_strategy or RetryStrategy.NONE
        self.max_retries = max_retries if max_retries is not None else 3
        self.retry_delay = retry_delay if retry_delay is not None else 0.5
        self.backoff_factor = backoff_factor if backoff_factor is not None else 2.0
        self.retry_on_exceptions = retry_on_exceptions
        self.max_retry_time = max_retry_time
        
        # Validate function
        if self.func is None:
            raise ValueError("Tool requires a function")
        
        # Analyze function
        self._is_async = inspect.iscoroutinefunction(self.func)
        
        # Generate enhanced schema from function signature
        self.args_schema = self._generate_enhanced_schema()
        
        # Setup retry configuration
        self._retry_config = self._setup_retry_config()
    
    def _generate_enhanced_schema(self) -> Optional[Type]:
        """
        Generate enhanced Pydantic schema using the schema utilities.
        
        This uses the enhanced schema generation that includes rich type information,
        constraints, enum handling, and better descriptions.
        """
        if not self.func:
            return None
            
        try:
            return create_enhanced_pydantic_model_from_signature(
                func=self.func,
                func_name=self.func.__name__,
                param_descriptions=self.param_descriptions
            )
        except Exception as e:
            logger.warning(f"Failed to generate enhanced schema for tool '{self.name}': {e}")
            # Fallback to basic schema generation
            return self._generate_basic_schema()
    
    def _generate_basic_schema(self) -> Optional[Type]:
        """
        Fallback basic schema generation if enhanced schema fails.
        """
        try:
            sig = inspect.signature(self.func)
            type_hints = get_type_hints(self.func)
            
            fields = {}
            
            for param_name, param in sig.parameters.items():
                # Skip self, cls, *args, and **kwargs parameters
                if param_name in ('self', 'cls'):
                    continue
                if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
                    continue
                
                # Get type annotation
                param_type = type_hints.get(param_name, Any)
                
                # Handle default values
                if param.default == param.empty:
                    field_info = Field(description=self.param_descriptions.get(param_name, ""))
                else:
                    field_info = Field(
                        default=param.default,
                        description=self.param_descriptions.get(param_name, "")
                    )
                
                fields[param_name] = (param_type, field_info)
            
            # Create the model
            model_name = f"{self.func.__name__}Schema"
            return create_model(model_name, **fields)
        
        except Exception as e:
            logger.error(f"Failed to generate even basic schema for tool '{self.name}': {e}")
            return None
    
    def _setup_retry_config(self) -> Dict[str, Any]:
        """Setup retry configuration using RetryManager."""
        # Handle None case for retry_on_exceptions
        retry_exceptions = self.retry_on_exceptions if self.retry_on_exceptions is not None else []
        
        return RetryManager.configure_retry(
            strategy=self.retry_strategy,
            max_retries=self.max_retries,
            retry_delay=self.retry_delay,
            backoff_factor=self.backoff_factor,
            retry_on_exceptions=retry_exceptions,
            max_retry_time=self.max_retry_time
        )
    
    def validate_parameters(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """
        Validate tool parameters against the generated schema.
        
        Args:
            args: Dictionary of arguments to validate
            
        Returns:
            Dict of validated and parsed arguments
            
        Raises:
            ValueError: If validation fails with detailed error message
        """
        if not self.args_schema:
            logger.warning(f"Tool '{self.name}' has no schema for validation")
            return args
        
        try:
            # Validate and parse arguments using Pydantic schema
            validated_model = self.args_schema(**args)
            return validated_model.model_dump()
        except Exception as validation_error:
            # Create detailed error message with enhanced context
            error_context = {
                "tool_name": self.name,
                "function_name": self.func.__name__ if self.func else "unknown",
                "provided_args": args,
                "validation_error": str(validation_error)
            }
            
            if "missing" in str(validation_error).lower():
                required_fields = [
                    name for name, field in self.args_schema.model_fields.items() 
                    if field.is_required()
                ]
                provided_fields = list(args.keys())
                missing_fields = [f for f in required_fields if f not in provided_fields]
                error_context.update({
                    "error_type": "missing_parameters",
                    "missing_fields": missing_fields,
                    "required_fields": required_fields,
                    "provided_fields": provided_fields
                })
                error_details = f"Missing required parameters: {missing_fields}. Required: {required_fields}, Provided: {provided_fields}"
                
            elif "extra" in str(validation_error).lower():
                allowed_fields = list(self.args_schema.model_fields.keys())
                provided_fields = list(args.keys())
                extra_fields = [f for f in provided_fields if f not in allowed_fields]
                error_context.update({
                    "error_type": "unexpected_parameters", 
                    "extra_fields": extra_fields,
                    "allowed_fields": allowed_fields,
                    "provided_fields": provided_fields
                })
                error_details = f"Unexpected parameters: {extra_fields}. Allowed: {allowed_fields}, Provided: {provided_fields}"
                
            else:
                error_context["error_type"] = "validation_error"
                error_details = str(validation_error)
            
            # Create enhanced error with context
            enhanced_error = ValueError(f"Parameter validation failed for tool '{self.name}': {error_details}")
            enhanced_error.error_context = error_context  # type: ignore
            
            logger.error(f"Parameter validation failed for tool '{self.name}'", extra=error_context)
            raise enhanced_error
    
    def get_parameter_info(self) -> Dict[str, Any]:
        """
        Get detailed information about tool parameters for debugging.
        
        Returns:
            Dictionary with parameter information including types, defaults, and requirements
        """
        if not self.args_schema:
            return {"error": "No schema available"}
        
        param_info = {}
        for name, field in self.args_schema.model_fields.items():
            param_info[name] = {
                "type": str(field.annotation) if hasattr(field, 'annotation') else "unknown",
                "required": field.is_required(),
                "default": field.default if not field.is_required() else None,
                "description": field.description or ""
            }
        
        return {
            "tool_name": self.name,
            "function_name": self.func.__name__ if self.func else "unknown",
            "parameters": param_info,
            "total_params": len(param_info),
            "required_params": sum(1 for info in param_info.values() if info["required"]),
            "retry_config": {
                "strategy": self.retry_strategy.value if self.retry_strategy else "none",
                "max_retries": self.max_retries,
                "retry_enabled": self._retry_config["retry_enabled"]
            }
        }
    
    def get_examples(self) -> List[Dict[str, Any]]:
        """Return examples of using this tool."""
        return self.examples
    
    def get_tool_definition(self) -> Dict[str, Any]:
        """
        Return the tool definition in OpenAI function calling format.
        
        This is tool-specific functionality for OpenAI integration.
        """
        try:
            # Convert Pydantic schema to OpenAI format
            if self.args_schema:
                # Try to use enhanced schema if available
                if hasattr(self.args_schema, '__enhanced_openai_schema__'):
                    parameters = self.args_schema.__enhanced_openai_schema__
                else:
                    # Fallback to standard schema conversion
                    schema_dict = self.args_schema.model_json_schema()
                    properties = schema_dict.get("properties", {})
                    required = schema_dict.get("required", [])
                    
                    # Remove Pydantic-specific fields
                    for prop_name, prop_def in properties.items():
                        prop_def.pop("title", None)
                    
                    parameters = {
                        "type": "object",
                        "properties": properties,
                        "required": required
                    }
            else:
                parameters = {
                    "type": "object",
                    "properties": {},
                    "required": []
                }
            
            return {
                "type": "function",
                "function": {
                    "name": self.name,
                    "description": self.description,
                    "parameters": parameters
                }
            }
        except Exception as e:
            logger.warning(f"Failed to generate tool definition for tool '{self.name}': {e}")
            return {
                "type": "function",
                "function": {
                    "name": self.name,
                    "description": self.description,
                    "parameters": {
                        "type": "object",
                        "properties": {},
                        "required": []
                    }
                }
            }
    
    @property
    def input_schema_openai(self) -> Dict[str, Any]:
        """Get OpenAI schema for compatibility."""
        tool_def = self.get_tool_definition()
        return tool_def["function"]["parameters"]
    
    def register_with_agent(self, agent) -> None:
        """Register this tool with an agent."""
        if hasattr(agent, 'register_tool'):
            agent.register_tool(self)
        elif hasattr(agent, 'register_executable'):
            agent.register_executable(self)
        else:
            raise ValueError(f"Agent does not support tool registration")
    
    def register_with_agents(self, agents: List) -> None:
        """Register this tool with multiple agents."""
        for agent in agents:
            self.register_with_agent(agent)
    
    @property
    def role(self) -> ExecutionType:
        """Tools have TOOL role."""
        return ExecutionType.TOOL
    
    async def _execute_with_retry(self, validated_args: Dict[str, Any]) -> Any:
        """Execute the function with retry logic."""
        async def execute_function():
            # Check function signature to see if it accepts parameters
            sig = inspect.signature(self.func)
            params = [p for p in sig.parameters.values() if p.name not in ('self', 'cls')]
            
            # Execute function
            if self._is_async:
                if len(params) == 0:
                    return await self.func()
                else:
                    return await self.func(**validated_args)
            else:
                if len(params) == 0:
                    return self.func()
                else:
                    return self.func(**validated_args)
        
        # Execute with retry if enabled
        if self._retry_config["retry_enabled"]:
            try:
                return await RetryManager.execute_with_retry(
                    execute_function,
                    self._retry_config
                )
            except Exception as e:
                # Enhance error with tool context
                error_context = {
                    "tool_name": self.name,
                    "function_name": self.func.__name__ if self.func else "unknown",
                    "retry_attempts": self._retry_config.get("max_attempts", 1) - 1,
                    "retry_strategy": self.retry_strategy.value if self.retry_strategy else "none"
                }
                
                enhanced_error = type(e)(f"Tool '{self.name}' failed after retries: {str(e)}")
                enhanced_error.error_context = error_context  # type: ignore
                enhanced_error.__cause__ = e
                
                logger.error(f"Tool '{self.name}' failed after retries", extra=error_context)
                raise enhanced_error
        else:
            return await execute_function()
    
    async def _do(self, input: str, context: ExecutionContext) -> AsyncIterator[Event]:
        """
        Execute the wrapped function using Executable protocol.
        
        Args:
            input: Input string (will be parsed as JSON if needed)
            context: Execution context
            
        Yields:
            Event.delta with progress updates and final result
        """
        # Parse input
        if isinstance(input, str):
            try:
                args = json.loads(input)
            except json.JSONDecodeError as e:
                logger.debug(f"Tool '{self.name}' received non-JSON string input, treating as plain text: {e}")
                args = {"input": input}
        elif isinstance(input, dict):
            args = input
        else:
            logger.debug(f"Tool '{self.name}' received non-dict input, wrapping in input field")
            args = {"input": input}
        
        # Check function signature to see if it accepts parameters
        sig = inspect.signature(self.func)
        params = [p for p in sig.parameters.values() if p.name not in ('self', 'cls')]
        
        # Validate parameters against schema if available
        if len(params) > 0 and self.args_schema:
            try:
                validated_args = self.validate_parameters(args)
                logger.debug(f"Tool '{self.name}' parameters validated successfully")
            except ValueError as validation_error:
                logger.error(f"Tool '{self.name}' parameter validation failed: {validation_error}")
                raise validation_error
        else:
            # No parameters expected or no schema available
            validated_args = args
        
        # Execute function with retry logic
        try:
            result = await self._execute_with_retry(validated_args)
        except Exception as e:
            logger.error(f"Tool '{self.name}' execution failed: {e}")
            # Re-raise the exception to let the caller handle it
            raise
        
        # Emit result
        yield Event.delta(
            call_id=context.call_id,
            content=result,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata
        )


# Backward compatibility alias
BaseTool = Tool
