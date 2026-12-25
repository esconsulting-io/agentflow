from __future__ import annotations

import json

import pytest

from agentflow_core.model_requests.response_formats import (
    JsonObjectResponseValidationError,
    JsonSchemaResponseValidationError,
    strict_json_schema,
    validate_json_object_response,
    validate_json_schema_response,
    validate_response_format,
    validate_strict_json_schema_response_format,
)


def test_strict_json_schema_requires_every_property() -> None:
    response_format = strict_json_schema(
        "guardrail_verdict",
        properties={
            "state": {"type": "integer"},
            "label": {"type": "string"},
            "evidence": {"type": ["string", "null"]},
        },
    )

    schema = response_format["json_schema"]["schema"]
    assert schema["required"] == ["state", "label", "evidence"]


def test_strict_json_schema_rejects_partial_required_list() -> None:
    with pytest.raises(ValueError, match="every property"):
        strict_json_schema(
            "guardrail_verdict",
            properties={
                "state": {"type": "integer"},
                "label": {"type": "string"},
                "evidence": {"type": ["string", "null"]},
            },
            required=["state", "label"],
        )


def test_strict_json_schema_rejects_empty_properties() -> None:
    with pytest.raises(ValueError, match="at least one property"):
        strict_json_schema("empty", properties={})


def test_validate_strict_json_schema_response_format_accepts_exact_contract() -> None:
    response_format = strict_json_schema("workflow_response", properties={"answer": {"type": "string"}})

    assert validate_strict_json_schema_response_format(response_format) is response_format


def test_validate_response_format_accepts_json_object_contract() -> None:
    response_format = {"type": "json_object"}

    assert validate_response_format(response_format) is response_format


@pytest.mark.parametrize(
    "response_format",
    [
        {"type": "json_object", "extra": True},
        {"type": "json"},
    ],
)
def test_validate_response_format_rejects_invalid_json_object_contract(response_format: dict) -> None:
    with pytest.raises(ValueError, match="response_format"):
        validate_response_format(response_format)


@pytest.mark.parametrize(
    ("format_name", "valid_value", "invalid_value"),
    [
        ("date-time", "2026-07-22T12:34:56Z", "2026-07-22"),
        ("time", "12:34:56Z", "25:00:00Z"),
        ("date", "2026-07-22", "2026-13-40"),
        ("duration", "P3DT4H", "three days"),
        ("email", "person@example.com", "not-an-email"),
        ("hostname", "example.com", "-bad.example"),
        ("ipv4", "192.0.2.1", "999.1.1.1"),
        ("ipv6", "2001:db8::1", "2001:::1"),
        ("uuid", "123e4567-e89b-12d3-a456-426614174000", "not-a-uuid"),
    ],
)
def test_response_format_accepts_and_enforces_supported_string_formats(
    format_name: str, valid_value: str, invalid_value: str
) -> None:
    response_format = strict_json_schema(
        "workflow_response",
        properties={"answer": {"type": "string", "format": format_name}},
    )

    assert validate_strict_json_schema_response_format(response_format) is response_format
    validate_json_schema_response(json.dumps({"answer": valid_value}), response_format)
    with pytest.raises(JsonSchemaResponseValidationError, match="format"):
        validate_json_schema_response(json.dumps({"answer": invalid_value}), response_format)


def test_response_format_allows_self_contained_references_and_keyword_shaped_property_names() -> None:
    response_format = strict_json_schema(
        "workflow_response",
        properties={
            "answer": {"$ref": "#/$defs/answer"},
            "child": {"$ref": "#"},
            "$ref": {"type": "boolean"},
            "$dynamicRef": {"type": "boolean"},
        },
    )
    schema = response_format["json_schema"]["schema"]
    schema["$defs"] = {"answer": {"type": "string"}}

    assert validate_strict_json_schema_response_format(response_format) is response_format


@pytest.mark.parametrize(
    ("response_format", "error"),
    [
        ({"type": "json_object"}, "exactly 'type' and 'json_schema'"),
        (
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "workflow response",
                    "strict": True,
                    "schema": {"type": "object"},
                },
            },
            "letters, numbers, underscores, or hyphens",
        ),
        (
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "workflow_response",
                    "strict": False,
                    "schema": {"type": "object"},
                },
            },
            "must be true",
        ),
        (
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "workflow_response",
                    "strict": True,
                    "schema": {"type": "string"},
                },
            },
            "must be 'object'",
        ),
        (
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "workflow_response",
                    "strict": True,
                    "schema": {"type": "object", "properties": {"answer": 5}},
                },
            },
            "is invalid",
        ),
        (
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "workflow_response",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {
                            "first": {"type": "string"},
                            "second": {"type": "string"},
                        },
                        "required": ["first", "first"],
                        "additionalProperties": False,
                    },
                },
            },
            "is invalid",
        ),
        (
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "workflow_response",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {"answer": {"$ref": "https://example.com/answer.json"}},
                        "required": ["answer"],
                        "additionalProperties": False,
                    },
                },
            },
            "must resolve within the response JSON Schema",
        ),
        (
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "workflow_response",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {"answer": {"$ref": "#/$defs/answer"}},
                        "required": ["answer"],
                        "additionalProperties": False,
                    },
                },
            },
            "must resolve within the response JSON Schema",
        ),
    ],
)
def test_validate_strict_json_schema_response_format_rejects_non_contract_shapes(
    response_format: dict,
    error: str,
) -> None:
    with pytest.raises(ValueError, match=error):
        validate_strict_json_schema_response_format(response_format)


def test_validate_json_schema_response_accepts_matching_json() -> None:
    response_format = strict_json_schema("workflow_response", properties={"answer": {"type": "string"}})

    validate_json_schema_response('{"answer":"done"}', response_format)


def test_validate_json_object_response_accepts_json_object() -> None:
    validate_json_object_response('{"answer":"done"}')


@pytest.mark.parametrize("content", ["not json", "[1,2,3]", '"answer"', "NaN"])
def test_validate_json_object_response_rejects_invalid_candidates(content: str) -> None:
    with pytest.raises(JsonObjectResponseValidationError):
        validate_json_object_response(content)


@pytest.mark.parametrize(
    ("property_schema", "error"),
    [
        ({"type": "string", "pattern": "^(a+)+$"}, "regex constraints"),
        (
            {"properties": {"value": {"type": "string"}}},
            "response_format.json_schema.schema.properties.answer.*without type 'object'",
        ),
        (
            {"type": "object", "properties": {"value": {"type": "string"}}},
            "response_format.json_schema.schema.properties.answer.required",
        ),
        ({"type": "array"}, "response_format.json_schema.schema.properties.answer.items"),
        (
            {"type": "string", "items": {"type": "string"}},
            "response_format.json_schema.schema.properties.answer.items.*type 'array'",
        ),
        (
            {
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
            },
            "response_format.json_schema.schema.properties.answer.additionalProperties",
        ),
    ],
)
def test_response_format_rejects_unsafe_or_non_strict_nested_schemas(
    property_schema: dict,
    error: str,
) -> None:
    response_format = strict_json_schema("workflow_response", properties={"answer": property_schema})

    with pytest.raises(ValueError, match=error):
        validate_strict_json_schema_response_format(response_format)


@pytest.mark.parametrize("keyword", ["allOf", "oneOf", "not", "if", "prefixItems", "$id"])
def test_response_format_rejects_keywords_outside_native_structured_output_subset(keyword: str) -> None:
    values: dict[str, object] = {
        "allOf": [{"type": "string"}],
        "oneOf": [{"type": "string"}],
        "not": {"type": "number"},
        "if": {"type": "string"},
        "prefixItems": [{"type": "string"}],
        "$id": "https://example.com/answer.json",
    }
    property_schema: dict[str, object] = {"type": "string", keyword: values[keyword]}
    response_format = strict_json_schema("workflow_response", properties={"answer": property_schema})

    with pytest.raises(ValueError, match="unsupported native structured-output keyword"):
        validate_strict_json_schema_response_format(response_format)


@pytest.mark.parametrize(
    "property_schema",
    [
        {"type": "string", "format": "uri"},
        {"type": "number", "format": "date"},
    ],
)
def test_response_format_rejects_unsupported_or_non_string_formats(property_schema: dict) -> None:
    response_format = strict_json_schema("workflow_response", properties={"answer": property_schema})

    with pytest.raises(ValueError, match="format.*requires a string schema and one of"):
        validate_strict_json_schema_response_format(response_format)


def test_response_format_rejects_boolean_subschemas() -> None:
    response_format = strict_json_schema("workflow_response", properties={"answer": True})

    with pytest.raises(ValueError, match="must be a JSON Schema object"):
        validate_strict_json_schema_response_format(response_format)


def test_response_format_enforces_native_schema_depth_limit() -> None:
    property_schema: dict[str, object] = {"type": "string"}
    for _ in range(9):
        property_schema = {"anyOf": [property_schema]}
    response_format = strict_json_schema("workflow_response", properties={"answer": property_schema})

    with pytest.raises(ValueError, match="maximum schema nesting depth of 10"):
        validate_strict_json_schema_response_format(response_format)


@pytest.mark.parametrize(
    ("content", "error"),
    [
        ("not json", "not valid JSON"),
        ('{"answer":3}', r"does not match the JSON schema \(type\)"),
        ('{"answer":"done","extra":true}', r"does not match the JSON schema \(additionalProperties\)"),
    ],
)
def test_validate_json_schema_response_rejects_invalid_candidates(content: str, error: str) -> None:
    response_format = strict_json_schema("workflow_response", properties={"answer": {"type": "string"}})

    with pytest.raises(JsonSchemaResponseValidationError, match=error):
        validate_json_schema_response(content, response_format)


@pytest.mark.parametrize(
    ("content", "rejected_content"),
    [
        ('{"answer":"top-secret-value"}', "top-secret-value"),
        ('{"answer":NaN}', "NaN"),
    ],
)
def test_response_validation_error_does_not_echo_rejected_content(content: str, rejected_content: str) -> None:
    response_format = strict_json_schema(
        "workflow_response",
        properties={"answer": {"type": "string", "maxLength": 3}},
    )

    with pytest.raises(JsonSchemaResponseValidationError) as exc_info:
        validate_json_schema_response(content, response_format)

    assert rejected_content not in str(exc_info.value)


def test_recursive_validation_failure_is_reported_as_a_contract_error() -> None:
    response_format = strict_json_schema("workflow_response", properties={"answer": {"type": "string"}})
    response_format["json_schema"]["schema"]["$ref"] = "#"

    with pytest.raises(JsonSchemaResponseValidationError, match="recursion limit"):
        validate_json_schema_response('{"answer":"done"}', response_format)


@pytest.mark.parametrize(
    ("format_name", "value", "accepted"),
    [
        ("iri", "https://例え.jp/é?q=\ue000#é", True),
        ("iri", "https://example.com/\U0001f600", True),
        ("iri", "http://[::1]:8080/", True),
        ("iri", "/é", False),
        ("iri", "https://example.com/\ue000", False),
        ("iri", "https://example.com/a b", False),
        ("iri", "https://example.com/%zz", False),
        ("iri", "https://example.com/\n", False),
        ("iri-reference", "/é?q#f", True),
        ("iri-reference", "1é:b", False),
        ("iri-reference", "#a#b", False),
        ("uri", "https://example.com/é", False),
        # The other formats whose packages this project lists itself instead of through a jsonschema extra.
        ("idn-hostname", "a..b", False),
        ("hostname", "-a.example", False),
        ("duration", "P1X", False),
        ("json-pointer", "a", False),
        ("date-time", "2026-12-19", False),
        ("uri-template", "/{a", False),
    ],
)
def test_json_schema_response_string_formats_are_checked(format_name: str, value: str, accepted: bool) -> None:
    response_format = {"json_schema": {"schema": {"type": "string", "format": format_name}}}

    if accepted:
        validate_json_schema_response(json.dumps(value), response_format)
    else:
        with pytest.raises(JsonSchemaResponseValidationError, match=r"\(format\)"):
            validate_json_schema_response(json.dumps(value), response_format)


@pytest.mark.parametrize(
    "body",
    [
        '{"value":1,"value":2}',
        '{"value":{"a":1,"a":2}}',
        '{"value":1e400}',
        '{"value":9007199254740992}',
        '{"value":-9007199254740993}',
    ],
)
def test_structured_objects_reject_ambiguous_or_nonportable_values(body):
    with pytest.raises(JsonObjectResponseValidationError):
        validate_json_object_response(body)


def test_schema_preserves_exact_ids_as_strings_and_safe_integer_boundary():
    schema = strict_json_schema("record", properties={"id": {"type": "string"}, "count": {"type": "integer"}})
    payload = {"id": "9007199254740993", "count": 9007199254740991}
    assert validate_json_schema_response(json.dumps(payload), schema) == payload
