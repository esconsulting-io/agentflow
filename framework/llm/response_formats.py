"""Builders for OpenAI-style response_format dicts used in LLM calls."""

from typing import Any


def strict_json_schema(
    name: str,
    properties: dict[str, Any],
    required: list[str] | None = None,
) -> dict[str, Any]:
    """Build a strict json_schema response_format dict.

    Produces the boilerplate wrapper that every structured-output call needs:
    ``{"type": "json_schema", "json_schema": {"name": ..., "strict": True, "schema": ...}}``.
    """
    if not properties:
        raise ValueError("strict_json_schema requires at least one property")
    schema_required = list(properties)
    if required is not None and (len(required) != len(schema_required) or set(required) != set(schema_required)):
        raise ValueError(
            "strict_json_schema requires every property to be required; use nullable property types for optional values"
        )
    return {
        "type": "json_schema",
        "json_schema": {
            "name": name,
            "strict": True,
            "schema": {
                "type": "object",
                "properties": properties,
                "required": schema_required,
                "additionalProperties": False,
            },
        },
    }


def to_responses_text_format(response_format: dict[str, Any]) -> dict[str, Any]:
    """Convert chat-completions response_format into Responses API text.format."""
    if response_format.get("type") != "json_schema":
        return response_format

    json_schema = response_format.get("json_schema")
    if not isinstance(json_schema, dict):
        raise ValueError("response_format.json_schema must be an object")
    name = json_schema.get("name")
    schema = json_schema.get("schema")
    strict = json_schema.get("strict", False)
    if not isinstance(name, str) or not isinstance(schema, dict):
        raise ValueError("response_format.json_schema requires string name and object schema")
    if not isinstance(strict, bool):
        raise ValueError("response_format.json_schema.strict must be a boolean")

    return {
        "type": "json_schema",
        "name": name,
        "schema": schema,
        "strict": strict,
    }
