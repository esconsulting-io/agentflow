"""
Schema generation utilities for tools and agents.

This module provides enhanced schema generation capabilities that extract rich type
information from function signatures to create better OpenAI-compatible schemas.
"""

import inspect
import re
from typing import Any, Dict, List, Optional, Type, Callable, Union, get_type_hints, get_origin, get_args, Literal
from enum import Enum

from pydantic import BaseModel, Field, create_model

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


def extract_rich_type_information(param_type: Any, param_name: str) -> Dict[str, Any]:
    """
    Extract rich information from type hints for enhanced LLM guidance.
    
    Args:
        param_type: The type annotation from function signature
        param_name: Name of the parameter for context
        
    Returns:
        Dict with rich type information including constraints, enums, descriptions
    """
    info = {
        "base_type": "string",  # Default fallback
        "constraints": {},
        "enum_values": [],
        "format_hints": [],
        "python_type": str(param_type)
    }
    
    # Handle typing module types
    origin = get_origin(param_type)
    args = get_args(param_type)
    
    # Handle Any type specially - should allow any type
    if param_type is Any or str(param_type) == "typing.Any":
        info.update({
            "base_type": "any",  # Special marker for Any type
            "format_hints": ["Accepts any type of value"]
        })
        return info
    
    # Basic type mapping
    if param_type in (str, int, float, bool):
        type_map = {str: "string", int: "integer", float: "number", bool: "boolean"}
        info["base_type"] = type_map[param_type]
        
    # Handle Optional[T] or Union[T, None]  
    elif origin is Union:
        non_none_types = [arg for arg in args if arg is not type(None)]
        if len(non_none_types) == 1:
            # This is Optional[T]
            info.update(extract_rich_type_information(non_none_types[0], param_name))
            info["constraints"]["nullable"] = True
            info["format_hints"].append("Optional parameter")
        else:
            # Multiple types union
            info["base_type"] = "string"  # Fallback for complex unions
            info["format_hints"].append(f"Union of: {[str(t) for t in non_none_types]}")
            
    # Handle Literal types (enum-like)
    elif origin is Literal:
        info["base_type"] = "string"
        info["enum_values"] = list(args)
        info["constraints"]["enum"] = list(args)
        info["format_hints"].append(f"Must be one of: {', '.join(map(str, args))}")
        
    # Handle List types - FIXED: More flexible for OpenAI reality
    elif origin is list:
        info["base_type"] = "array"
        if args:
            item_info = extract_rich_type_information(args[0], f"{param_name}_item")
            
            # CRITICAL FIX: Handle the List[Dict[str, Any]] vs primitive array mismatch
            if item_info["base_type"] == "object":
                # OpenAI often sends primitive arrays instead of object arrays
                # Make the schema flexible to accept both
                info["items"] = {
                    "oneOf": [
                        {"type": "object", "additionalProperties": True},  # Accept objects
                        {"type": "string"},    # Accept strings
                        {"type": "number"},    # Accept numbers  
                        {"type": "integer"},   # Accept integers
                        {"type": "boolean"},   # Accept booleans
                        {"type": "null"}       # Accept null
                    ]
                }
                info["format_hints"].append("Accepts arrays of mixed types (objects, primitives, etc.)")
            else:
                # For non-object types, use the original logic but be more permissive
                info["items"] = {
                    "type": item_info["base_type"],
                    **item_info.get("constraints", {})
                }
                # Still include additionalProperties if present
                if "additionalProperties" in item_info:
                    info["items"]["additionalProperties"] = item_info["additionalProperties"]
                if item_info["enum_values"]:
                    info["items"]["enum"] = item_info["enum_values"]
                    
    # Handle Dict types - FIXED: More flexible for OpenAI reality
    elif origin is dict:
        info["base_type"] = "object"
        # Always allow flexible object structure since OpenAI is unpredictable
        info["additionalProperties"] = True
        
        # Add helpful description but don't enforce strict typing
        if len(args) >= 2:
            value_info = extract_rich_type_information(args[1], f"{param_name}_value")
            if value_info["base_type"] != "any":
                info["format_hints"].append(f"Expected value type: {value_info['base_type']}, but accepts any type")
        
        info["format_hints"].append("Flexible object structure - accepts any key-value pairs")
            
    # Handle Enum types
    elif inspect.isclass(param_type) and issubclass(param_type, Enum):
        info["base_type"] = "string"
        info["enum_values"] = [e.value for e in param_type]
        info["constraints"]["enum"] = info["enum_values"]
        info["format_hints"].append(f"Enum values: {', '.join(info['enum_values'])}")
        
    # Special handling for common string patterns
    elif param_type is str:
        info["base_type"] = "string"
        # Add format hints based on parameter name
        if "email" in param_name.lower():
            info["constraints"]["format"] = "email"
            info["format_hints"].append("Should be a valid email address")
        elif "url" in param_name.lower():
            info["constraints"]["format"] = "uri"
            info["format_hints"].append("Should be a valid URL")
        elif "date" in param_name.lower():
            info["format_hints"].append("Date format (ISO 8601 recommended)")
        elif "id" in param_name.lower():
            info["format_hints"].append("Unique identifier")
            
    return info


def create_enhanced_openai_schema(
    func: Callable,
    func_name: str, 
    param_descriptions: Dict[str, str]
) -> Dict[str, Any]:
    """
    Create an OpenAI-compatible schema with maximum information extraction.
    
    Args:
        func: Function to generate schema for
        func_name: Name of the function
        param_descriptions: Parameter descriptions from docstring
        
    Returns:
        Rich OpenAI function schema with enhanced parameter information
    """
    sig = inspect.signature(func)
    
    try:
        type_hints = get_type_hints(func)
    except Exception as e:
        logger.warning(f"Could not resolve type hints for {func_name}: {e}")
        type_hints = {}
    
    # Build OpenAI schema properties
    properties = {}
    required = []
    
    for param_name, param in sig.parameters.items():
        # Skip self, cls, *args, and **kwargs parameters
        if param_name in ("self", "cls"):
            continue
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
            
        param_type = type_hints.get(param_name, param.annotation)
        if param_type is inspect.Parameter.empty:
            param_type = Any
            
        # Extract rich type information
        type_info = extract_rich_type_information(param_type, param_name)
        
        # Handle default values
        default_info = {}
        if param.default is not inspect.Parameter.empty:
            default_info = {
                "has_default": True,
                "default_value": param.default,
                "default_description": f"Defaults to {param.default}"
            }
            
            # Add context about default values
            if isinstance(param.default, str):
                default_info["default_description"] += f" (string: '{param.default}')"
            elif isinstance(param.default, (int, float)):
                default_info["default_description"] += f" (number: {param.default})"
            elif param.default is None:
                default_info["default_description"] = "Optional parameter (defaults to None)"
        else:
            default_info = {
                "has_default": False,
                "default_description": "Required parameter"
            }
        
        # Build comprehensive description
        base_description = param_descriptions.get(param_name, "")
        description_parts = []
        if base_description:
            description_parts.append(base_description)
            
        # Add type constraints and hints
        if type_info["format_hints"]:
            description_parts.extend(type_info["format_hints"])
            
        # Add default information
        if default_info["default_description"]:
            description_parts.append(default_info["default_description"])
            
        # Combine into rich description
        full_description = ". ".join(description_parts) if description_parts else ""
        
        # Build property schema
        prop_schema = {
            "type": type_info["base_type"],
            "description": full_description
        }
        
        # Add constraints
        prop_schema.update(type_info["constraints"])
        
        # Add enum values if present
        if type_info["enum_values"]:
            prop_schema["enum"] = type_info["enum_values"]
            
        # Add array item information
        if "items" in type_info:
            prop_schema["items"] = type_info["items"]
            
        # Add object property information
        if "additionalProperties" in type_info:
            prop_schema["additionalProperties"] = type_info["additionalProperties"]
            
        properties[param_name] = prop_schema
        
        # Track required parameters
        if not default_info["has_default"]:
            required.append(param_name)
    
    # Build final schema
    schema = {
        "type": "object",
        "properties": properties
    }
    
    if required:
        schema["required"] = required
        
    return schema


def create_enhanced_pydantic_model_from_signature(
    func: Callable[..., Any], 
    func_name: str, 
    param_descriptions: Dict[str, str]
) -> Type[BaseModel]:
    """
    Enhanced version that creates Pydantic model with rich OpenAI schema information.
    Uses the enhanced schema generation for better LLM guidance.
    """
    # Generate the enhanced OpenAI schema first
    enhanced_schema = create_enhanced_openai_schema(func, func_name, param_descriptions)
    
    # Convert back to Pydantic model fields format  
    sig = inspect.signature(func)
    fields = {}
    
    try: 
        type_hints = get_type_hints(func)
    except Exception as e: 
        logger.warning(f"Could not resolve type hints for {func_name}: {e}. Falling back to signature.")
        type_hints = {p.name: p.annotation for p in sig.parameters.values()}
        
    for name, param in sig.parameters.items():
        if name in ("self", "cls"): 
            continue
        
        # Skip **kwargs parameters - they're for framework context injection
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            continue
            
        param_type = type_hints.get(name, Any)
        if param_type is inspect.Parameter.empty or param_type is inspect.Signature.empty: 
            param_type = Any
            logger.warning(f"Missing type hint for parameter '{name}' in tool '{func_name}'. Defaulting to Any.")
            
        if isinstance(param_type, str): 
            logger.debug(f"Parameter '{name}' in tool '{func_name}' has string annotation '{param_type}'. Pydantic will attempt resolution.")
            
        default_value = param.default
        
        # Use enhanced description from our schema generation
        enhanced_description = enhanced_schema["properties"].get(name, {}).get("description", "")
        
        if default_value is inspect.Parameter.empty: 
            fields[name] = (param_type, Field(..., description=enhanced_description))
        else: 
            fields[name] = (param_type, Field(default=default_value, description=enhanced_description))
    
    safe_model_name = re.sub(r"\W|^(?=\d)", "_", f"{func_name.capitalize()}InputModel")
    if not safe_model_name[0].isalpha() and safe_model_name[0] != "_": 
        safe_model_name = "_" + safe_model_name
        
    dynamic_model = create_model(safe_model_name, **fields)
    
    # Store the enhanced schema on the model for later use
    dynamic_model.__enhanced_openai_schema__ = enhanced_schema  # type: ignore
    
    return dynamic_model 