"""Names for JSON values whose shape the code deliberately does not own.

Use ``JsonObject`` in a signature only for a genuinely open JSON object: a JSONB metadata bag, an artifact's
``state``/``content`` document, or a payload whose keys belong to an extension or client. When the keys are known,
declare a Pydantic model or a ``TypedDict`` instead (rulebook TYPE-2). The alias is checked like ``dict[str, Any]``,
so it changes no runtime behaviour; what it adds is a reviewed statement that the openness is intended.
"""

from typing import Any, TypeAlias

JsonObject: TypeAlias = dict[str, Any]
"""A JSON object with caller- or extension-owned keys."""


def json_object_arg(value: JsonObject | None, field_name: str) -> JsonObject:
    """Return the JSON-object value for an optional service argument."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{field_name} must be a JSON object")
    return value


def reject_non_json_constant(_: str) -> None:
    """Reject non-JSON numeric constants such as NaN and Infinity while decoding."""
    raise ValueError


__all__ = ["JsonObject", "json_object_arg", "reject_non_json_constant"]
