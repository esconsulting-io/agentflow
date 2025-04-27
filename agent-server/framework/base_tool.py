import asyncio
import inspect
import logging
from typing import Callable, Any, Dict, Optional, List, Type
from pydantic import BaseModel, create_model, ValidationError

from error_handling import ToolError # Assuming error_handling is accessible

logger = logging.getLogger(__name__)

class BaseTool:
    """
    Wraps a Python function, providing input validation, retry logic,
    structured error handling, and metadata storage.
    """
    DEFAULT_RETRIES = 1
    RETRY_DELAY_SECONDS = 0.5 # Simple fixed delay for now

    def __init__(
        self,
        func: Callable[..., Any],
        name: str,
        description: str,
        tags: Optional[List[str]] = None,
        group: Optional[str] = None,
        max_retries: Optional[int] = None,
    ):
        if not callable(func):
            raise TypeError("func must be a callable")
        if not asyncio.iscoroutinefunction(func):
             raise TypeError(f"Tool function '{name}' must be async")

        self.func = func
        self.name = name
        self.description = description
        self.tags = tags or []
        self.group = group or "General"
        self.max_retries = max_retries if max_retries is not None else 1
        
        # Validate that the function is async
        if not asyncio.iscoroutinefunction(self.func):
            raise TypeError(f"Tool function '{self.name}' must be async")
            
        # Generate Pydantic model from function signature
        try:
            self.input_schema = self._generate_pydantic_schema()
            self.input_model = self._create_pydantic_model()
        except Exception as e:
            logger.error(f"Failed to initialize tool '{self.name}': {e}")
            raise

        logger.debug(f"Initialized BaseTool: {self.name} (Group: {self.group}, Tags: {self.tags})")

    def _generate_pydantic_schema(self) -> Dict[str, Any]:
        """Generate JSON schema from the function's type hints."""
        sig = inspect.signature(self.func)
        parameters = sig.parameters
        
        properties = {}
        required = []

        for name, param in parameters.items():
            if param.annotation is inspect.Parameter.empty:
                 raise TypeError(f"Tool '{self.name}': Parameter '{name}' must have a type hint.")

            param_type = param.annotation
            param_info = {
                "title": name.capitalize().replace('_', ' '),
                # Basic type mapping (can be expanded)
                "type": self._map_type_to_json_schema(param_type) 
            }
            
            # Attempt to get description from docstring
            # TODO: Improve docstring parsing for parameter descriptions
            if self.func.__doc__:
                doc_lines = self.func.__doc__.strip().split('\n')
                for i, line in enumerate(doc_lines):
                    line = line.strip()
                    # Match param in different docstring formats
                    if line.startswith(f":param {name}:") or line.startswith(f"@param {name}"):
                        param_info["description"] = line.split(":", 2)[-1].strip()
                        break
                    # Match parameter in Google-style docstring format
                    elif line.startswith(f"{name}:") and i > 0 and "Args:" in doc_lines[i-1]:
                        param_info["description"] = line.split(":", 1)[-1].strip()
                        break
                    # Match parameter in plain doc format (Name: description)
                    elif line.startswith(f"{name}:") and i > 0 and any(header in doc_lines[i-2:i] for header in ["Parameters:", "Args:", "Arguments:"]):
                        param_info["description"] = line.split(":", 1)[-1].strip()
                        break
            
            properties[name] = param_info
            if param.default is inspect.Parameter.empty:
                required.append(name)

        return {
            "type": "object",
            "properties": properties,
            "required": required,
        }
        
    def _map_type_to_json_schema(self, param_type: Type) -> str:
        """Maps Python types to JSON schema types, handling Optional and Union."""
        # Need typing module for get_origin/get_args
        import typing 
        
        origin = typing.get_origin(param_type)
        args = typing.get_args(param_type)

        # Handle Optional[T] and Union[T, None] by mapping T
        if origin is typing.Union:
            non_none_args = [arg for arg in args if arg is not type(None)]
            if len(non_none_args) == 1:
                # It was Optional[T] or Union[T, NoneType]
                origin = typing.get_origin(non_none_args[0]) # Check origin of inner type
                param_type = non_none_args[0] # Continue mapping with the inner type T
                args = typing.get_args(param_type)
            # Handle Union[int, float] -> number
            elif set(non_none_args) == {int, float}:
                return "number"
            # Fallback for other Unions: map the first type
            elif non_none_args:
                 first_type = non_none_args[0]
                 logger.warning(f"Mapping Union type '{param_type}' to first type '{first_type}' for tool '{self.name}'.")
                 # Update origin/param_type/args to map the first type
                 origin = typing.get_origin(first_type)
                 param_type = first_type
                 args = typing.get_args(param_type)
            else: 
                 # If only None was in Union, map to null? Or string fallback?
                 logger.warning(f"Unsupported Union type '{param_type}' resulting in None for tool '{self.name}'. Using 'string' fallback.")
                 return "string"

        # Handle basic types and List/Dict origins
        if param_type is str: return "string"
        if param_type is int: return "integer"
        if param_type is float: return "number"
        if param_type is bool: return "boolean"
        # Check origin for List/Dict as well as direct type comparison
        if origin is dict or param_type is dict or origin is Dict: return "object"
        if origin is list or param_type is list or origin is List: return "array"
        
        # Handle Pydantic models
        if isinstance(param_type, type) and issubclass(param_type, BaseModel):
            return "object"
        
        # Final fallback for unrecognized types
        logger.warning(f"Unsupported type hint '{param_type}' (Origin: {origin}) for tool '{self.name}'. Using 'string' as fallback.")
        return "string" 

    def _create_pydantic_model(self) -> Type[BaseModel]:
        """Create a Pydantic model for input validation based on the schema."""
        try:
            sig = inspect.signature(self.func)
            fields = {}
            for name, param in sig.parameters.items():
                if isinstance(param.annotation, type) and issubclass(param.annotation, BaseModel):
                    # If the parameter is a Pydantic model, use it directly
                    fields[name] = (param.annotation, param.default if param.default is not inspect.Parameter.empty else ...)
                else:
                    # For other types, use the annotation as is
                    fields[name] = (param.annotation, param.default if param.default is not inspect.Parameter.empty else ...)
            
            return create_model(
                f"{self.name.capitalize()}InputModel",
                **fields
            )
        except Exception as e:
            logger.error(f"Failed to create Pydantic model for tool '{self.name}': {e}")
            raise TypeError(f"Could not create input model for tool '{self.name}' due to invalid type hints or defaults.") from e

    async def __call__(self, **kwargs: Any) -> Any:
        """Execute the tool with validation, retries, and error handling."""
        validated_inputs = None
        try:
            # 1. Validate Inputs
            # Handle Pydantic model instances in kwargs
            processed_kwargs = {}
            sig = inspect.signature(self.func)
            for name, param in sig.parameters.items():
                if name in kwargs:
                    if isinstance(param.annotation, type) and issubclass(param.annotation, BaseModel):
                        # If the parameter expects a Pydantic model
                        if isinstance(kwargs[name], dict):
                            # Convert dict to model instance
                            processed_kwargs[name] = param.annotation(**kwargs[name])
                        elif isinstance(kwargs[name], param.annotation):
                            # Use model instance directly
                            processed_kwargs[name] = kwargs[name]
                        else:
                            raise ValidationError(f"Invalid type for {name}: expected {param.annotation.__name__}")
                    else:
                        processed_kwargs[name] = kwargs[name]

            # Validate with the input model
            model_instance = self.input_model(**processed_kwargs)
            validated_inputs = {
                name: (
                    value.model_dump() if isinstance(value, BaseModel)
                    else value
                )
                for name, value in model_instance.model_dump().items()
            }
            logger.debug(f"Validated inputs for {self.name}: {validated_inputs}")
        
        except ValidationError as e:
            logger.error(f"Input validation failed for tool {self.name}: {e}")
            return ToolError(
                tool_name=self.name,
                error_type="VALIDATION",
                message=str(e),
                inputs=kwargs,
                is_retryable=False # Validation errors are typically not retryable
            )
        except Exception as e: # Catch other unexpected validation errors
             logger.exception(f"Unexpected error during input validation for tool {self.name}: {e}")
             return ToolError(
                 tool_name=self.name,
                 error_type="VALIDATION",
                 message=f"Unexpected validation error: {e}",
                 inputs=kwargs,
                 is_retryable=False
             )

        # 2. Execute with Retries
        last_exception = None
        for attempt in range(self.max_retries + 1):
            try:
                logger.info(f"Executing tool '{self.name}' (Attempt {attempt + 1}/{self.max_retries + 1}) with args: {validated_inputs}")
                # Ensure we pass validated inputs
                result = await self.func(**validated_inputs)
                logger.info(f"Tool '{self.name}' executed successfully.")
                return result # Success
            
            except asyncio.CancelledError:
                 logger.warning(f"Tool '{self.name}' execution was cancelled.")
                 raise # Propagate cancellation
            
            except Exception as e:
                last_exception = e
                logger.warning(f"Attempt {attempt + 1} failed for tool '{self.name}': {e}")
                if attempt < self.max_retries:
                     await asyncio.sleep(self.RETRY_DELAY_SECONDS) # Simple fixed delay
                else:
                     logger.error(f"Tool '{self.name}' failed after {self.max_retries + 1} attempts.")

        # 3. Handle Final Failure
        logger.error(f"Final execution error for tool '{self.name}': {last_exception}")
        error = ToolError(
            tool_name=self.name,
            error_type="EXECUTION",
            message=str(last_exception),
            inputs=validated_inputs,
            is_retryable=True
        )
        
        # Set error context if available
        if hasattr(last_exception, 'context'):
            error.context = last_exception.context
        
        return error

    def get_openai_format(self) -> Dict[str, Any]:
         """Return the tool definition in OpenAI function calling format."""
         return {
             "type": "function",
             "function": {
                 "name": self.name,
                 "description": self.description,
                 "parameters": self.input_schema,
             },
         } 