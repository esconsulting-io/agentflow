"""Contracts and builders for OpenAI-style ``response_format`` values."""

import json
import math
import re
from typing import Annotated, Any, Literal, cast
from urllib.parse import quote

from jsonschema.exceptions import SchemaError, ValidationError
from jsonschema.validators import Draft202012Validator
from pydantic import ConfigDict, Field, with_config
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012
from rfc3986_validator import validate_rfc3986
from typing_extensions import TypedDict

from agentflow_core.utils.json_types import reject_non_json_constant

# RFC 3987 "ucschar" and "iprivate": what an IRI may contain, percent-encoded or not, beyond a URI's characters.
_UCSCHAR = re.compile(
    "[\u00a0-\ud7ff\uf900-\ufdcf\ufdf0-\uffef"
    + "".join(f"{chr(plane << 16)}-{chr((plane << 16) + 0xFFFD)}" for plane in range(1, 14))
    + chr(0xE1000)
    + "-"
    + chr(0xEFFFD)
    + "]"
)
_IPRIVATE = re.compile("[\ue000-\uf8ff\U000f0000-\U000ffffd\U00100000-\U0010fffd]")


def _is_iri(instance: object, rule: str) -> bool:
    """RFC 3987 section 3.1: an IRI is a URI once its non-ASCII characters are percent-encoded."""
    if not isinstance(instance, str):
        return True

    def encode(match: re.Match[str]) -> str:
        return quote(match.group(), safe="")

    rest, hash_sign, fragment = _UCSCHAR.sub(encode, instance).partition("#")
    path, question_mark, query = rest.partition("?")
    # Private-use characters are allowed in the query only.
    uri = f"{path}{question_mark}{_IPRIVATE.sub(encode, query)}{hash_sign}{fragment}"
    return not uri.endswith("\n") and validate_rfc3986(uri, rule) is not None


@Draft202012Validator.FORMAT_CHECKER.checks("iri")
def _is_absolute_iri(instance: object) -> bool:
    return _is_iri(instance, "URI")


@Draft202012Validator.FORMAT_CHECKER.checks("iri-reference")
def _is_iri_reference(instance: object) -> bool:
    return _is_iri(instance, "URI_reference")


_RESPONSE_FORMAT_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_OBJECT_SCHEMA_KEYWORDS = ("properties", "required", "additionalProperties")
_ALLOWED_SCHEMA_KEYWORDS = frozenset(
    (
        "$defs",
        "$ref",
        "type",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "anyOf",
        "enum",
        "const",
        "description",
        "title",
        "format",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minItems",
        "maxItems",
    )
)
_SUPPORTED_STRING_FORMATS = frozenset(
    ("date-time", "time", "date", "duration", "email", "hostname", "ipv4", "ipv6", "uuid")
)
_MAX_SCHEMA_DEPTH = 10
_MAX_SCHEMA_PROPERTIES = 5_000
_MAX_SCHEMA_STRING_CHARS = 120_000
_MAX_SCHEMA_ENUM_VALUES = 1_000
_LARGE_ENUM_THRESHOLD = 250
_MAX_LARGE_ENUM_STRING_CHARS = 15_000
_SCHEMA_VALUE_KEYS = ("items",)
_SCHEMA_ARRAY_KEYS = ("anyOf",)
_SCHEMA_MAP_KEYS = ("$defs", "properties")


class ResponseFormatValidationError(ValueError):
    """A completed assistant response did not satisfy its response format."""


class JsonObjectResponseValidationError(ResponseFormatValidationError):
    """A completed assistant response was not a valid JSON object."""


class JsonSchemaResponseValidationError(ResponseFormatValidationError):
    """A completed assistant response did not satisfy its requested schema."""


@with_config(ConfigDict(extra="forbid"))
class JsonObjectResponseFormat(TypedDict):
    """Request contract for any valid JSON object."""

    type: Literal["json_object"]


@with_config(ConfigDict(extra="forbid"))
class StrictJsonSchemaDefinition(TypedDict):
    """Named strict JSON Schema supplied to the model provider."""

    name: str
    strict: Literal[True]
    schema: dict[str, Any]


@with_config(ConfigDict(extra="forbid"))
class JsonSchemaResponseFormat(TypedDict):
    """Request contract for provider-enforced strict structured output."""

    type: Literal["json_schema"]
    json_schema: StrictJsonSchemaDefinition


ResponseFormat = Annotated[
    JsonObjectResponseFormat | JsonSchemaResponseFormat,
    Field(discriminator="type"),
]


def _validate_response_schema(schema: dict[str, Any], path: str) -> None:
    root = DRAFT202012.create_resource(schema)
    resources = [(root, Registry().resolver_with_root(root), path, 1)]
    property_count = 0
    relevant_string_chars = 0
    enum_value_count = 0
    while resources:
        resource, resolver, resource_path, depth = resources.pop()
        if depth > _MAX_SCHEMA_DEPTH:
            raise ValueError(f"'{resource_path}' exceeds the maximum schema nesting depth of {_MAX_SCHEMA_DEPTH}")
        contents = resource.contents
        if not isinstance(contents, dict):
            raise ValueError(f"'{resource_path}' must be a JSON Schema object")
        if "pattern" in contents or "patternProperties" in contents:
            raise ValueError(f"'{resource_path}' cannot use regex constraints")
        unsupported = next((key for key in contents if key not in _ALLOWED_SCHEMA_KEYWORDS), None)
        if unsupported is not None:
            raise ValueError(f"'{resource_path}.{unsupported}' uses an unsupported native structured-output keyword")

        schema_type = contents.get("type")
        is_object = schema_type == "object" or (isinstance(schema_type, list) and "object" in schema_type)
        is_array = schema_type == "array" or (isinstance(schema_type, list) and "array" in schema_type)
        is_string = schema_type == "string" or (isinstance(schema_type, list) and "string" in schema_type)
        if "format" in contents:
            format_name = contents["format"]
            if not is_string or not isinstance(format_name, str) or format_name not in _SUPPORTED_STRING_FORMATS:
                supported = ", ".join(sorted(_SUPPORTED_STRING_FORMATS))
                raise ValueError(f"'{resource_path}.format' requires a string schema and one of: {supported}")
        if any(keyword in contents for keyword in _OBJECT_SCHEMA_KEYWORDS) and not is_object:
            raise ValueError(f"'{resource_path}' uses object constraints without type 'object'")
        if is_array and "items" not in contents:
            raise ValueError(f"'{resource_path}.items' is required for type 'array'")
        if "items" in contents and not is_array:
            raise ValueError(f"'{resource_path}.items' requires type 'array'")
        if is_object:
            properties = contents.get("properties", {})
            property_count += len(properties)
            relevant_string_chars += sum(len(name) for name in properties)
            required = contents.get("required", [])
            if set(required) != set(properties):
                raise ValueError(f"'{resource_path}.required' must include every property exactly once")
            if contents.get("additionalProperties") is not False:
                raise ValueError(f"'{resource_path}.additionalProperties' must be false")

        definitions = contents.get("$defs", {})
        relevant_string_chars += sum(len(name) for name in definitions)
        enum_values = contents.get("enum", ())
        enum_value_count += len(enum_values)
        enum_string_chars = sum(len(value) for value in enum_values if isinstance(value, str))
        relevant_string_chars += enum_string_chars
        const_value = contents.get("const")
        if isinstance(const_value, str):
            relevant_string_chars += len(const_value)
        if property_count > _MAX_SCHEMA_PROPERTIES:
            raise ValueError(f"Response JSON Schema cannot contain more than {_MAX_SCHEMA_PROPERTIES} properties")
        if relevant_string_chars > _MAX_SCHEMA_STRING_CHARS:
            raise ValueError(
                "Response JSON Schema property, definition, enum, and const strings cannot exceed "
                f"{_MAX_SCHEMA_STRING_CHARS} characters"
            )
        if enum_value_count > _MAX_SCHEMA_ENUM_VALUES:
            raise ValueError(f"Response JSON Schema cannot contain more than {_MAX_SCHEMA_ENUM_VALUES} enum values")
        if len(enum_values) > _LARGE_ENUM_THRESHOLD and enum_string_chars > _MAX_LARGE_ENUM_STRING_CHARS:
            raise ValueError(
                f"A response JSON Schema enum with more than {_LARGE_ENUM_THRESHOLD} values cannot exceed "
                f"{_MAX_LARGE_ENUM_STRING_CHARS} string characters"
            )

        reference = contents.get("$ref")
        if isinstance(reference, str):
            try:
                resolver.lookup(reference)
            except Unresolvable as exc:
                raise ValueError(f"'{resource_path}.$ref' must resolve within the response JSON Schema") from exc

        children: list[tuple[str, Any]] = []
        children.extend((key, contents[key]) for key in _SCHEMA_VALUE_KEYS if key in contents)
        children.extend(
            (f"{key}[{index}]", child)
            for key in _SCHEMA_ARRAY_KEYS
            for index, child in enumerate(contents.get(key, ()))
        )
        children.extend(
            (f"{key}.{name}", child) for key in _SCHEMA_MAP_KEYS for name, child in contents.get(key, {}).items()
        )
        for child_path, child in children:
            if not isinstance(child, dict):
                raise ValueError(f"'{resource_path}.{child_path}' must be a JSON Schema object")
            child_resource = DRAFT202012.create_resource(child)
            resources.append(
                (
                    child_resource,
                    resolver.in_subresource(child_resource),
                    f"{resource_path}.{child_path}",
                    depth + 1,
                )
            )


def validate_strict_json_schema_response_format(value: Any) -> dict[str, Any]:
    """Validate a strict JSON Schema response format.

    The outer wrapper is exact, and every object schema follows the strict
    native-output requirements. Regex constraints are excluded because the
    local validator cannot execute untrusted patterns with a time bound.
    """
    if not isinstance(value, dict):
        raise ValueError("'response_format' must be an object")
    if set(value) != {"type", "json_schema"}:
        raise ValueError("'response_format' must contain exactly 'type' and 'json_schema'")
    if value.get("type") != "json_schema":
        raise ValueError("'response_format.type' must be 'json_schema'")

    json_schema = value.get("json_schema")
    if not isinstance(json_schema, dict):
        raise ValueError("'response_format.json_schema' must be an object")
    if set(json_schema) != {"name", "strict", "schema"}:
        raise ValueError("'response_format.json_schema' must contain exactly 'name', 'strict', and 'schema'")

    name = json_schema.get("name")
    if not isinstance(name, str) or _RESPONSE_FORMAT_NAME_PATTERN.fullmatch(name) is None:
        raise ValueError("'response_format.json_schema.name' must be 1-64 letters, numbers, underscores, or hyphens")
    if json_schema.get("strict") is not True:
        raise ValueError("'response_format.json_schema.strict' must be true")

    schema = json_schema.get("schema")
    if not isinstance(schema, dict):
        raise ValueError("'response_format.json_schema.schema' must be an object")
    if schema.get("type") != "object":
        raise ValueError("'response_format.json_schema.schema.type' must be 'object'")

    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise ValueError(f"'response_format.json_schema.schema' is invalid: {exc.message}") from exc
    _validate_response_schema(schema, "response_format.json_schema.schema")

    return value


def validate_response_format(value: Any) -> ResponseFormat:
    """Validate an agent response format without repairing malformed values."""
    if not isinstance(value, dict):
        raise ValueError("'response_format' must be an object")
    response_type = value.get("type")
    if response_type == "json_object":
        if set(value) != {"type"}:
            raise ValueError("'response_format' for 'json_object' must contain exactly 'type'")
        return cast(ResponseFormat, value)
    if response_type == "json_schema":
        return cast(ResponseFormat, validate_strict_json_schema_response_format(value))
    raise ValueError("'response_format.type' must be 'json_object' or 'json_schema'")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate response property")
    return obj


def _portable_number(raw: str) -> int | float:
    number = float(raw) if "." in raw or "e" in raw.lower() else int(raw)
    if isinstance(number, float) and not math.isfinite(number):
        raise ValueError("Non-finite response number")
    if abs(number) > 2**53 - 1:
        raise ValueError("Use a string for integers outside the safe JavaScript range")
    return number


def _load_json_response(
    content: str,
    error_type: type[ResponseFormatValidationError],
) -> Any:
    try:
        return json.loads(
            content,
            parse_constant=reject_non_json_constant,
            parse_int=_portable_number,
            parse_float=_portable_number,
            object_pairs_hook=_unique_object,
        )
    except (ValueError, RecursionError) as exc:
        raise error_type("Response is not valid JSON.") from exc


def validate_json_object_response(content: str) -> dict[str, Any]:
    """Fail unless ``content`` is a valid JSON object."""
    payload = _load_json_response(content, JsonObjectResponseValidationError)
    if not isinstance(payload, dict):
        raise JsonObjectResponseValidationError("Response is not a JSON object.")
    return payload


def validate_json_schema_response(content: str, response_format: dict[str, Any]) -> dict[str, Any]:
    """Fail unless ``content`` is JSON that satisfies ``response_format``."""

    payload = _load_json_response(content, JsonSchemaResponseValidationError)

    schema = response_format["json_schema"]["schema"]
    try:
        Draft202012Validator(
            schema,
            format_checker=Draft202012Validator.FORMAT_CHECKER,
        ).validate(payload)
    except ValidationError as exc:
        keyword = exc.validator if isinstance(exc.validator, str) else "validation"
        raise JsonSchemaResponseValidationError(f"Response does not match the JSON schema ({keyword}).") from exc
    except RecursionError as exc:
        raise JsonSchemaResponseValidationError("Response schema validation exceeded its recursion limit.") from exc
    return payload


def validate_response(content: str, response_format: dict[str, Any]) -> dict[str, Any]:
    """Fail unless ``content`` satisfies the requested response format."""
    if response_format.get("type") == "json_object":
        return validate_json_object_response(content)
    if response_format.get("type") == "json_schema":
        return validate_json_schema_response(content, response_format)
    raise ResponseFormatValidationError("Response format is unsupported.")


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
