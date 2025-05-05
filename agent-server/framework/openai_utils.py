import json
import logging
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field, ValidationError, create_model

from .models import ChunkType, MessageRole  # Import Enums

logger = logging.getLogger(__name__)

# Cache for Pydantic models created from tool schemas
tool_models_cache = {}


def convert_to_openai_messages(messages: list[dict]) -> list[dict]:
    """Convert rich history format to OpenAI format."""
    openai_messages = []
    for msg in messages:
        # Handle both dict and Pydantic model cases
        if hasattr(msg, "get"):  # Dictionary-like
            role = msg.get("role")
            content = msg.get("content")
            tool_calls = msg.get("tool_calls")
            tool_call_id = msg.get("tool_call_id") 
            name = msg.get("name")
        else:  # Assume Pydantic model with attributes
            role = getattr(msg, "role", None)
            content = getattr(msg, "content", None)
            tool_calls = getattr(msg, "tool_calls", None)
            tool_call_id = getattr(msg, "tool_call_id", None)
            name = getattr(msg, "name", None)
            
        # Filter roles for OpenAI compatibility
        if role in ["user", "assistant", "tool", "system"]:
            openai_msg = {
                "role": role,
                "content": content,  # Allow content to be None (e.g., for tool calls)
            }

            # Include necessary fields if present
            if tool_calls:
                openai_msg["tool_calls"] = tool_calls
            if tool_call_id:
                openai_msg["tool_call_id"] = tool_call_id
            if name:  # For tool role
                openai_msg["name"] = name

            # Filter out messages with None content unless it's a tool call message
            if (
                openai_msg["content"] is not None
                or openai_msg.get("tool_calls") is not None
                or openai_msg["role"] == "tool"
            ):
                openai_messages.append(openai_msg)

    return openai_messages


def convert_mcp_tools_to_openai_format(mcp_tools: list[dict]) -> list[dict]:
    """Convert MCP tools to OpenAI format, skipping malformed entries."""
    # This function is DEPRECATED as MCP is removed.
    logger.warning(
        "convert_mcp_tools_to_openai_format is deprecated and should not be called."
    )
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
    if isinstance(result, str | int | float | bool | type(None)):
        return str(result)

    # Handle structured data (dicts and lists)
    if isinstance(result, dict | list):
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
            return json.dumps(
                result.model_dump(), indent=2, default=str, ensure_ascii=False
            )
        except Exception as e:
            logger.warning(f"Failed to serialize Pydantic model: {e}")

    # Final fallback for any other type
    return str(result)


def create_error_chunk(
    error_message: str,
    tool_call_id: str | None = None,
    name: str | None = None,
    error_type: str | None = None,
    execution_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Creates a standardized error chunk for the streaming protocol."""
    error_payload = {"message": error_message}
    if error_type:
        error_payload["type"] = error_type

    chunk = {
        "type": ChunkType.ERROR,  # Use Enum value
        "role": MessageRole.TOOL,  # Use Enum value (Error relates to tool execution context)
        "content": None,
        "error": error_payload,
        # Include tool_call_id and name if available, matching tool_end structure
        "tool_call_id": tool_call_id,
        "name": name,
        "execution_context": execution_context or {},
    }
    # Remove None values for cleaner output
    chunk = {k: v for k, v in chunk.items() if v is not None}
    return chunk


# These Pydantic model generation functions might be less necessary now
# if BaseTool handles its own validation internally.
# Keeping them for now in case they are useful elsewhere.


def create_pydantic_model_from_schema(
    tool_name: str, schema: dict[str, Any]
) -> type[BaseModel]:
    """Create a Pydantic model from a JSON schema, using a cache."""
    cache_key = f"{tool_name}_{json.dumps(schema, sort_keys=True)}"
    if cache_key in tool_models_cache:
        return tool_models_cache[cache_key]

    properties = schema.get("properties", {})
    required = schema.get("required", [])

    fields = {}
    for prop_name, prop_schema in properties.items():
        field_type = Any  # Default to Any
        pydantic_type = prop_schema.get("type")
        # Basic JSON Schema to Python type mapping
        if pydantic_type == "string":
            field_type = str
        elif pydantic_type == "number":
            field_type = float
        elif pydantic_type == "integer":
            field_type = int
        elif pydantic_type == "boolean":
            field_type = bool
        elif pydantic_type == "array":
            # Handle array items type if specified
            items_schema = prop_schema.get("items", {})
            items_type = items_schema.get("type", "string")
            if items_type == "string":
                field_type = list[str]
            elif items_type == "integer":
                field_type = list[int]
            elif items_type == "number":
                field_type = list[float]
            elif items_type == "boolean":
                field_type = list[bool]
            elif items_type == "object":
                field_type = list[dict[str, Any]]
            else:
                field_type = list[Any]
        elif pydantic_type == "object":
            # Handle object properties if specified
            properties = prop_schema.get("properties", {})
            if properties:
                # If we have property info, we could create a nested model
                # For simplicity, we'll use Dict[str, Any] but log the properties
                prop_names = list(properties.keys())
                logger.debug(
                    f"Object property '{prop_name}' has sub-properties: {prop_names}"
                )
            field_type = dict[str, Any]

        # Determine default value
        default_value = prop_schema.get(
            "default", ... if prop_name in required else None
        )

        fields[prop_name] = (
            field_type,
            Field(
                default=default_value,
                description=prop_schema.get("description", ""),
                title=prop_schema.get("title", prop_name),
                # TODO: Add other validation fields like enum, format?
            ),
        )

    model_name = f"{tool_name.capitalize().replace('_', '')}ArgsModel"
    # Ensure model name is valid Python identifier
    model_name = "".join(c for c in model_name if c.isalnum() or c == "_")
    if not model_name or not model_name[0].isalpha():
        model_name = f"DynamicArgsModel{uuid4().hex[:6]}"

    try:
        model = create_model(model_name, **fields)
        tool_models_cache[cache_key] = model
        return model
    except Exception as e:
        logger.error(
            f"Failed to create Pydantic model '{model_name}' for tool '{tool_name}': {e}"
        )
        raise TypeError(
            f"Could not create validation model for tool '{tool_name}'."
        ) from e


def validate_tool_arguments(
    tool_name: str, tool_args: dict[str, Any], schema: dict[str, Any]
) -> dict[str, Any]:
    """Validate tool arguments against the schema using a dynamically created Pydantic model."""
    try:
        model_class = create_pydantic_model_from_schema(tool_name, schema)
        model_instance = model_class(**tool_args)
        # Return validated data, excluding unset values if defaults were applied
        return model_instance.model_dump(exclude_unset=True)
    except ValidationError as e:
        error_messages = [
            f"{err.get('loc', ['unknown'])[0]}: {err.get('msg', 'Unknown error')}"
            for err in e.errors()
        ]
        error_text = ", ".join(error_messages)
        logger.error(
            f"Validation error for tool {tool_name} args {tool_args}: {error_text}"
        )
        raise ValueError(f"Invalid arguments for tool {tool_name}: {error_text}") from e
    except Exception as e:
        logger.error(f"Unexpected validation error for tool {tool_name}: {e}")
        raise ValueError(
            f"Unexpected validation error for tool {tool_name}: {e}"
        ) from e
