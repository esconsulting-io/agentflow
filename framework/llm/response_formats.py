"""Builders for OpenAI-style response_format dicts used in LLM calls."""

from typing import Any


def strict_json_schema(
    name: str,
    properties: dict[str, Any],
    required: list[str],
) -> dict[str, Any]:
    """Build a strict json_schema response_format dict.

    Produces the boilerplate wrapper that every structured-output call needs:
    ``{"type": "json_schema", "json_schema": {"name": ..., "strict": True, "schema": ...}}``.
    """
    return {
        "type": "json_schema",
        "json_schema": {
            "name": name,
            "strict": True,
            "schema": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }
