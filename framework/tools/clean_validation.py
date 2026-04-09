# pyright: reportCallIssue=false, reportArgumentType=false
"""
Clean parameter validation for tools.

This module provides simple, robust validation:
1. Pydantic model generation from function signatures
2. Optional model generation from JSON-schema-like tool schemas (UI-created tools)
3. Clear validation error messages
4. No silent fallbacks (fail fast and clear)
"""

import inspect
import json
from typing import Any, Literal, get_type_hints

from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model
from pydantic.fields import FieldInfo

from framework.exceptions import ToolValidationError
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

_JSON_SCHEMA_TYPE_TO_PYTHON: dict[str, Any] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "object": dict[str, Any],
    "array": list[Any],
}


def _inline_local_refs(node: Any, defs: dict[str, Any], ref_stack: tuple[str, ...] = ()) -> Any:
    """
    Inline local JSON Schema refs (e.g. "#/$defs/Foo") into the node.

    OpenAI tool schemas are more reliable when nested refs are expanded inline.
    """
    if isinstance(node, list):
        return [_inline_local_refs(item, defs, ref_stack) for item in node]

    if not isinstance(node, dict):
        return node

    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        def_name = ref.removeprefix("#/$defs/")
        target = defs.get(def_name)
        if isinstance(target, dict):
            if def_name in ref_stack:
                # Break recursive schema cycles (e.g., self-referential tree nodes).
                # Preserve local overrides when present; otherwise fall back to a
                # permissive object shape instead of recursing indefinitely.
                overrides = {k: v for k, v in node.items() if k != "$ref"}
                if not overrides:
                    return {"type": "object"}
                return {key: _inline_local_refs(value, defs, ref_stack) for key, value in overrides.items()}

            # Preserve non-$ref keys on the referencing node as overrides.
            overrides = {k: v for k, v in node.items() if k != "$ref"}
            merged = {**target, **overrides}
            return _inline_local_refs(merged, defs, ref_stack + (def_name,))

        logger.warning(
            "Unresolved local JSON schema ref '#/$defs/%s'; falling back to object schema.",
            def_name,
        )
        overrides = {k: v for k, v in node.items() if k != "$ref"}
        fallback: dict[str, Any] = {"type": "object"}
        if overrides:
            fallback.update({key: _inline_local_refs(value, defs, ref_stack) for key, value in overrides.items()})
        return fallback

    return {key: _inline_local_refs(value, defs, ref_stack) for key, value in node.items()}


def _json_schema_to_python_type(prop_name: str, prop_schema: dict[str, Any]) -> Any:
    """
    Map a limited JSON-schema property definition to a Python type.

    Supports:
    - primitive `type`
    - `enum` for constrained values (mapped to Literal)
    - array item typing for simple primitives/enums
    """
    enum_values = prop_schema.get("enum")
    if isinstance(enum_values, list) and enum_values:
        try:
            # Build Literal[value1, value2, ...] dynamically.
            return Literal.__getitem__(tuple(enum_values))
        except (json.JSONDecodeError, KeyError, TypeError):
            logger.warning(f"Failed to apply enum constraint for '{prop_name}', falling back to basic type mapping.")

    json_type = prop_schema.get("type")
    if json_type == "array":
        item_schema = prop_schema.get("items")
        if isinstance(item_schema, dict):
            item_type = _json_schema_to_python_type(f"{prop_name}[]", item_schema)
            try:
                return list[item_type]
            except (json.JSONDecodeError, KeyError, TypeError):
                return list[Any]
        return list[Any]

    return _JSON_SCHEMA_TYPE_TO_PYTHON.get(json_type, Any)


def create_model_from_openai_schema(schema: dict[str, Any] | None, *, model_name: str) -> type[BaseModel] | None:
    """
    Create a Pydantic model from an OpenAI-style JSON schema:
    {"type":"object","properties":{...},"required":[...]}

    This is intentionally conservative: it validates required fields and basic types,
    without attempting complex JSON Schema features.
    """
    if not schema or not isinstance(schema, dict):
        return None
    if schema.get("type") != "object":
        return None

    properties = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    if not isinstance(properties, dict):
        return None

    fields: dict[str, tuple[Any, FieldInfo]] = {}
    for prop_name, prop_schema in properties.items():
        if not isinstance(prop_name, str) or not prop_name:
            continue
        if not isinstance(prop_schema, dict):
            prop_schema = {}

        py_type = _json_schema_to_python_type(prop_name, prop_schema)
        description = prop_schema.get("description") or f"Parameter {prop_name}"

        if prop_name in required:
            fields[prop_name] = (py_type, Field(description=description))
        else:
            fields[prop_name] = (py_type, Field(default=None, description=description))

    if not fields:
        return None

    # Keep behavior strict: reject extra fields by default.
    model_config = ConfigDict(extra="forbid")
    return create_model(model_name, __config__=model_config, **fields)


def parse_tool_input_to_args(
    *,
    tool_name: str,
    raw_input: Any,
    args_model: type[BaseModel] | None,  # noqa: ARG001
) -> dict[str, Any]:
    """
    Parse tool input into an args dict with strict JSON handling.

    - dict inputs are passed through as-is
    - string inputs MUST be valid JSON objects
    - All other input types raise ToolValidationError

    No silent fallbacks - if input is malformed, we fail fast so the issue
    is immediately visible rather than masked.
    """
    if isinstance(raw_input, dict):
        return raw_input

    if isinstance(raw_input, str):
        try:
            parsed = json.loads(raw_input)
        except json.JSONDecodeError as e:
            # Truncate raw_input for error message if too long
            truncated = raw_input[:500] if len(raw_input) > 500 else raw_input
            raise ToolValidationError(
                message=f"Invalid JSON input for tool '{tool_name}': {e}",
                tool_name=tool_name,
                details={"raw_input": truncated},
            ) from e

        if isinstance(parsed, dict):
            return parsed

        raise ToolValidationError(
            message=(f"Tool '{tool_name}' expected a JSON object. Got {type(parsed).__name__}: {parsed}"),
            tool_name=tool_name,
            details={"parsed_type": type(parsed).__name__, "parsed_value": parsed},
        )

    raise ToolValidationError(
        message=f"Unsupported input type for tool '{tool_name}': {type(raw_input).__name__}",
        tool_name=tool_name,
        details={"raw_type": type(raw_input).__name__},
    )


def create_model_from_signature(
    func: Any, func_name: str, param_descriptions: dict[str, str] | None = None
) -> type[BaseModel] | None:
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
    except (TypeError, ValueError) as e:
        logger.warning(f"Failed to read signature for {func_name}: {e}")
        return None

    try:
        type_hints = get_type_hints(func)
    except (ValueError, TypeError, RuntimeError):
        # Be resilient to forward-ref / import issues; fall back to Any.
        type_hints = {}

    param_descriptions = param_descriptions or {}

    fields: dict[str, tuple[Any, FieldInfo]] = {}

    for param_name, param in sig.parameters.items():
        # Skip self, cls, *args, **kwargs
        if param_name in ("self", "cls"):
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
            fields[field_name] = (
                param_type,
                Field(description=description, **field_kwargs),
            )
        else:
            # Optional parameter with default
            fields[field_name] = (
                param_type,
                Field(default=param.default, description=description, **field_kwargs),
            )

    # If no fields, return None
    if not fields:
        return None

    # Create model class with strict config; reject extra fields consistently.
    model_name = f"{func_name}Parameters"
    has_aliases = any(isinstance(field_def[1], FieldInfo) and field_def[1].alias for field_def in fields.values())

    model_config = ConfigDict(extra="forbid", populate_by_name=has_aliases)
    try:
        return create_model(model_name, __config__=model_config, **fields)
    except (ValueError, TypeError, RuntimeError) as e:
        logger.warning(f"Failed to create model for {func_name}: {e}")
        return None


def validate_parameters_clean(args: dict[str, Any], param_model: type[BaseModel], tool_name: str) -> dict[str, Any]:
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

            error_details.append(
                {
                    "field": field_name,
                    "error_type": error_type,
                    "message": message,
                    "input_value": error.get("input", "not provided"),
                }
            )

        # Create detailed error context
        error_context = {
            "tool_name": tool_name,
            "validation_errors": error_details,
            "provided_args": args,
            "required_fields": [name for name, field in param_model.model_fields.items() if field.is_required()],
            "optional_fields": [name for name, field in param_model.model_fields.items() if not field.is_required()],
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

Required parameters: {error_context["required_fields"]}
Optional parameters: {error_context["optional_fields"]}
You provided: {list(args.keys())}

Please check the parameter names, types, and ensure all required parameters are provided."""

        raise ToolValidationError(message=llm_message, tool_name=tool_name, details=error_context) from e

    except Exception as e:
        # Handle any other validation errors
        error_context = {
            "tool_name": tool_name,
            "provided_args": args,
            "error_type": "unexpected_validation_error",
            "error_message": str(e),
        }

        raise ToolValidationError(
            message=f"Unexpected validation error for tool '{tool_name}': {str(e)}",
            tool_name=tool_name,
            details=error_context,
        ) from e


def get_parameter_schema_clean(param_model: type[BaseModel]) -> dict[str, Any]:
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
        defs = schema.get("$defs") or {}

        # Clean up the schema for OpenAI
        properties = _inline_local_refs(schema.get("properties", {}), defs)
        required = schema.get("required", [])

        # Remove Pydantic-specific fields while preserving actual property names.
        # Keys like "title" are valid parameter names inside a properties mapping.
        def _strip_pydantic_metadata(value: Any, *, in_properties_map: bool = False) -> Any:
            if isinstance(value, list):
                return [_strip_pydantic_metadata(item) for item in value]
            if not isinstance(value, dict):
                return value

            cleaned: dict[str, Any] = {}
            for key, item in value.items():
                if in_properties_map:
                    cleaned[key] = _strip_pydantic_metadata(item)
                    continue

                if key in {"title", "examples", "$defs"}:
                    continue

                if key == "properties" and isinstance(item, dict):
                    cleaned[key] = _strip_pydantic_metadata(item, in_properties_map=True)
                    continue

                cleaned[key] = _strip_pydantic_metadata(item)

            return cleaned

        properties = _strip_pydantic_metadata(properties, in_properties_map=True)

        return {"type": "object", "properties": properties, "required": required}

    except (ValueError, TypeError, RuntimeError) as e:
        logger.warning(f"Failed to generate schema: {e}")
        return {"type": "object", "properties": {}, "required": []}
