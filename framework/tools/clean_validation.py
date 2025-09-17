"""
Clean parameter validation for tools.

This module provides simple, robust validation:
1. Simple Pydantic model generation from function signatures
2. Clear validation error messages
3. No auto-conversion - fail fast and clear
4. Structured error reporting for LLM recovery
"""

import inspect
import json
from typing import Any, Dict, List, Optional, Type, get_type_hints
from pydantic import BaseModel, Field, ValidationError, create_model, ConfigDict
from pydantic.fields import FieldInfo

from framework.logging.enhanced_logger import get_logger
from config.error_handling import ToolValidationError

logger = get_logger()


def create_model_from_signature(
    func: Any,
    func_name: str,
    param_descriptions: Optional[Dict[str, str]] = None
) -> Optional[Type[BaseModel]]:
    """
    Create a simple Pydantic model from function signature.
    
    This creates a basic Pydantic model with type hints and descriptions.
    
    Args:
        func: Function to analyze
        func_name: Name of the function
        param_descriptions: Optional parameter descriptions
        
    Returns:
        Pydantic model class or None if no parameters
    """
    if not func:
        return None
        
    try:
        sig = inspect.signature(func)
        type_hints = get_type_hints(func)
        param_descriptions = param_descriptions or {}
        
        fields = {}
        
        for param_name, param in sig.parameters.items():
            # Skip self, cls, *args, **kwargs
            if param_name in ('self', 'cls'):
                continue
            if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
                continue
            
            # Get type annotation (default to Any if not specified)
            param_type = type_hints.get(param_name, Any)
            
            # Create field with description
            description = param_descriptions.get(param_name, f"Parameter {param_name}")

            # Handle schema field name conflict with BaseModel.schema attribute
            field_name = param_name
            if param_name == "schema":
                # Use alias to avoid conflict with BaseModel.schema
                field_name = "schema_param"
                field_kwargs = {"alias": "schema"}
            else:
                field_kwargs = {}

            if param.default == param.empty:
                # Required parameter
                fields[field_name] = (param_type, Field(description=description, **field_kwargs))
            else:
                # Optional parameter with default
                fields[field_name] = (param_type, Field(default=param.default, description=description, **field_kwargs))
        
        # If no fields, return None
        if not fields:
            return None
        
        # Create model class with configuration to handle field aliases
        model_name = f"{func_name}Parameters"

        # Check if any fields have aliases (like schema -> schema_param)
        has_aliases = any(
            isinstance(field_def[1], FieldInfo) and field_def[1].alias
            for field_def in fields.values()
        )

        if has_aliases:
            # Configure model to allow population by field name for aliases
            model_config = ConfigDict(populate_by_name=True)
            model_class = create_model(model_name, __config__=model_config, **fields)
        else:
            model_class = create_model(model_name, **fields)

        return model_class
        
    except Exception as e:
        logger.warning(f"Failed to create model for {func_name}: {e}")
        return None


def validate_parameters_clean(
    args: Dict[str, Any],
    param_model: Type[BaseModel],
    tool_name: str
) -> Dict[str, Any]:
    """
    Validate parameters using clean validation.
    
    This approach is simple and robust:
    1. Try to validate with Pydantic
    2. If it fails, create a clear, structured error message
    3. No auto-conversion - fail fast and clear
    
    Args:
        args: Arguments to validate
        param_model: Pydantic model for validation
        tool_name: Name of the tool (for error reporting)
        
    Returns:
        Validated arguments as dict
        
    Raises:
        ToolValidationError: If validation fails
    """
    try:
        # Simple validation - no auto-conversion
        validated_model = param_model(**args)
        return validated_model.model_dump()
        
    except ValidationError as e:
        # Create structured error message for LLM recovery
        error_details = []
        for error in e.errors():
            field_name = ".".join(str(loc) for loc in error["loc"])
            error_type = error["type"]
            message = error["msg"]
            
            error_details.append({
                "field": field_name,
                "error_type": error_type,
                "message": message,
                "input_value": error.get("input", "not provided")
            })
        
        # Create detailed error context
        error_context = {
            "tool_name": tool_name,
            "validation_errors": error_details,
            "provided_args": args,
            "required_fields": [
                name for name, field in param_model.model_fields.items()
                if field.is_required()
            ],
            "optional_fields": [
                name for name, field in param_model.model_fields.items()
                if not field.is_required()
            ]
        }
        
        # Create human-readable error message
        error_messages = []
        for detail in error_details:
            if detail["error_type"] == "missing":
                error_messages.append(f"Missing required parameter '{detail['field']}'")
            elif detail["error_type"] == "extra_forbidden":
                error_messages.append(f"Unexpected parameter '{detail['field']}'")
            elif detail["error_type"] == "type_error":
                error_messages.append(f"Parameter '{detail['field']}' has wrong type: {detail['message']}")
            else:
                error_messages.append(f"Parameter '{detail['field']}': {detail['message']}")
        
        error_summary = "; ".join(error_messages)
        
        # Create LLM-friendly error message
        llm_message = f"""Parameter validation failed for tool '{tool_name}':

{error_summary}

Required parameters: {error_context['required_fields']}
Optional parameters: {error_context['optional_fields']}
You provided: {list(args.keys())}

Please check the parameter names, types, and ensure all required parameters are provided."""
        
        raise ToolValidationError(
            message=llm_message,
            tool_name=tool_name,
            details=error_context
        )
        
    except Exception as e:
        # Handle any other validation errors
        error_context = {
            "tool_name": tool_name,
            "provided_args": args,
            "error_type": "unexpected_validation_error",
            "error_message": str(e)
        }
        
        raise ToolValidationError(
            message=f"Unexpected validation error for tool '{tool_name}': {str(e)}",
            tool_name=tool_name,
            details=error_context
        )


def get_parameter_schema_clean(param_model: Type[BaseModel]) -> Dict[str, Any]:
    """
    Get OpenAI-compatible schema from Pydantic model.
    
    This creates a clean, simple schema without complex patterns.
    
    Args:
        param_model: Pydantic model
        
    Returns:
        OpenAI-compatible schema dict
    """
    try:
        schema = param_model.model_json_schema()
        
        # Clean up the schema for OpenAI
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        
        # Remove Pydantic-specific fields
        for prop_name, prop_def in properties.items():
            # Remove title, examples, etc.
            prop_def.pop("title", None)
            prop_def.pop("examples", None)
            
        return {
            "type": "object",
            "properties": properties,
            "required": required
        }
        
    except Exception as e:
        logger.warning(f"Failed to generate schema: {e}")
        return {
            "type": "object",
            "properties": {},
            "required": []
        } 