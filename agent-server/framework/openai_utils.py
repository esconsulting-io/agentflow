import json
import logging
import time
from typing import List, Dict, Any, Union, Type
from uuid import uuid4

from openai.types.chat.chat_completion_chunk import (
    ChatCompletionChunk,
    Choice,
    ChoiceDelta,
)
from pydantic import BaseModel, ValidationError, create_model, Field

logger = logging.getLogger(__name__)

# Cache for Pydantic models created from tool schemas
tool_models_cache = {}

def convert_to_openai_messages(messages: List[Dict]) -> List[Dict]:
    """Convert rich history format to OpenAI format."""
    openai_messages = []
    for msg in messages:
        # Filter roles for OpenAI compatibility
        if msg.get("role") in ["user", "assistant", "tool", "system"]:
            openai_msg = {
                "role": msg["role"],
                "content": msg.get("content") # Allow content to be None (e.g., for tool calls)
            }
            
            # Include necessary fields if present
            if msg.get("tool_calls"):
                openai_msg["tool_calls"] = msg["tool_calls"]
            if msg.get("tool_call_id"):
                openai_msg["tool_call_id"] = msg["tool_call_id"]
            if msg.get("name"): # For tool role
                 openai_msg["name"] = msg["name"]
            
            # Filter out messages with None content unless it's a tool call message
            if openai_msg["content"] is not None or openai_msg.get("tool_calls") is not None:
                 openai_messages.append(openai_msg)
            elif openai_msg["role"] == "tool": # Keep tool results even if content is None/empty str?
                 openai_messages.append(openai_msg)
                 
    return openai_messages

def convert_mcp_tools_to_openai_format(mcp_tools: List[Dict]) -> List[Dict]:
    """Convert MCP tools to OpenAI format, skipping malformed entries."""
    # This function is DEPRECATED as MCP is removed.
    logger.warning("convert_mcp_tools_to_openai_format is deprecated and should not be called.")
    return []

def extract_tool_result(result: Any) -> str:
    """
    Extract text content from tool result with better structured data handling.
    
    Args:
        result: The result to convert to a string
        
    Returns:
        String representation of the result
    """
    # Handle simple scalar types directly
    if isinstance(result, (str, int, float, bool, type(None))):
        return str(result)
        
    # Handle structured data (dicts and lists)
    if isinstance(result, (dict, list)):
        try:
            # Use json.dumps with indentation for readability
            return json.dumps(result, indent=2, default=str, ensure_ascii=False)
        except Exception as e:
            logger.warning(f"Failed to serialize result to JSON: {e}")
            # Fall back to string representation
            return str(result)
            
    # Handle other objects (like Pydantic models)
    if hasattr(result, "model_dump"):
        try:
            # Try using Pydantic's model_dump if available
            return json.dumps(result.model_dump(), indent=2, default=str, ensure_ascii=False)
        except Exception as e:
            logger.warning(f"Failed to serialize Pydantic model: {e}")
            
    # Final fallback for any other type
    return str(result)

def create_error_chunk(error_message: str, model: str = "gpt-4o", tool_name: str = None, tool_call_id: str = None) -> Union[ChatCompletionChunk, Dict[str, Any]]:
    """Create a standardized error response for streaming.
    
    Returns either a ChatCompletionChunk (OpenAI format) or a Dict (custom format)
    based on whether tool-specific info is provided.
    """
    if tool_name or tool_call_id:
        # Custom format for tool-specific errors
        return {
            "type": "error",
            "error": error_message,
            "tool_name": tool_name,
            "tool_call_id": tool_call_id
        }
    
    # OpenAI format for general errors
    # Creating a fake chunk might be confusing; maybe use custom dict format always?
    # Let's standardize on the custom dict format for errors.
    return {
        "type": "error",
        "error": f"General Error: {error_message}"
    }
    # Previous implementation:
    # return ChatCompletionChunk(
    #     id=str(uuid4()),
    #     object="chat.completion.chunk",
    #     created=int(time.time()),
    #     model=model,
    #     choices=[
    #         Choice(
    #             index=0,
    #             delta=ChoiceDelta(content=f"Error: {error_message}"),
    #         )
    #     ],
    # )

# These Pydantic model generation functions might be less necessary now
# if BaseTool handles its own validation internally.
# Keeping them for now in case they are useful elsewhere.

def create_pydantic_model_from_schema(tool_name: str, schema: Dict[str, Any]) -> Type[BaseModel]:
    """Create a Pydantic model from a JSON schema, using a cache."""
    cache_key = f"{tool_name}_{json.dumps(schema, sort_keys=True)}"
    if cache_key in tool_models_cache:
        return tool_models_cache[cache_key]
    
    properties = schema.get("properties", {})
    required = schema.get("required", [])
    
    fields = {}
    for prop_name, prop_schema in properties.items():
        field_type = Any # Default to Any
        pydantic_type = prop_schema.get("type")
        # Basic JSON Schema to Python type mapping
        if pydantic_type == "string": field_type = str
        elif pydantic_type == "number": field_type = float
        elif pydantic_type == "integer": field_type = int
        elif pydantic_type == "boolean": field_type = bool
        elif pydantic_type == "array": 
            # Handle array items type if specified
            items_schema = prop_schema.get("items", {})
            items_type = items_schema.get("type", "string")
            if items_type == "string": field_type = List[str]
            elif items_type == "integer": field_type = List[int]
            elif items_type == "number": field_type = List[float]
            elif items_type == "boolean": field_type = List[bool]
            elif items_type == "object": field_type = List[Dict[str, Any]]
            else: field_type = List[Any]
        elif pydantic_type == "object":
            # Handle object properties if specified
            properties = prop_schema.get("properties", {})
            if properties:
                # If we have property info, we could create a nested model
                # For simplicity, we'll use Dict[str, Any] but log the properties
                prop_names = list(properties.keys())
                logger.debug(f"Object property '{prop_name}' has sub-properties: {prop_names}")
            field_type = Dict[str, Any]
        
        # Determine default value
        default_value = prop_schema.get("default", ... if prop_name in required else None)

        fields[prop_name] = (
            field_type, 
            Field(
                default=default_value, 
                description=prop_schema.get("description", ""),
                title=prop_schema.get("title", prop_name)
                # TODO: Add other validation fields like enum, format? 
            )
        )
    
    model_name = f"{tool_name.capitalize().replace('_', '')}ArgsModel"
    # Ensure model name is valid Python identifier
    model_name = ''.join(c for c in model_name if c.isalnum() or c == '_')
    if not model_name or not model_name[0].isalpha():
         model_name = f"DynamicArgsModel{uuid4().hex[:6]}"

    try:
        model = create_model(model_name, **fields)
        tool_models_cache[cache_key] = model
        return model
    except Exception as e:
        logger.error(f"Failed to create Pydantic model '{model_name}' for tool '{tool_name}': {e}")
        raise TypeError(f"Could not create validation model for tool '{tool_name}'.") from e

def validate_tool_arguments(tool_name: str, tool_args: Dict[str, Any], schema: Dict[str, Any]) -> Dict[str, Any]:
    """Validate tool arguments against the schema using a dynamically created Pydantic model."""
    try:
        model_class = create_pydantic_model_from_schema(tool_name, schema)
        model_instance = model_class(**tool_args)
        # Return validated data, excluding unset values if defaults were applied
        return model_instance.model_dump(exclude_unset=True) 
    except ValidationError as e:
        error_messages = [f"{err.get('loc', ['unknown'])[0]}: {err.get('msg', 'Unknown error')}" for err in e.errors()]
        error_text = ", ".join(error_messages)
        logger.error(f"Validation error for tool {tool_name} args {tool_args}: {error_text}")
        raise ValueError(f"Invalid arguments for tool {tool_name}: {error_text}") from e
    except Exception as e:
         logger.error(f"Unexpected validation error for tool {tool_name}: {e}")
         raise ValueError(f"Unexpected validation error for tool {tool_name}: {e}") from e 