"""Tool schemas ride every LLM call, so their size is TTFT.

Measured against the Responses API on gpt-5.4, the tool payload is the dominant
pre-first-token cost and it scales with *tokens*, not tool count: 12 large tools
(~7.6k tok) and 42 small ones (~7.7k tok) produced the same TTFT, while 0 tools
returned in 0.22s against 0.97s for the full 18.4k-token payload.

Compaction therefore has to remove bytes without removing meaning. These tests
pin both halves of that: what it drops, and what it must never touch.
"""

from __future__ import annotations

from jsonschema import Draft202012Validator
import pytest

from framework.tools.clean_validation import compact_tool_schema

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_nullable_union_collapses_to_a_nullable_type():
    schema = {
        "properties": {
            "note": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "default": None,
                "description": "Optional note.",
            }
        }
    }

    assert compact_tool_schema(schema) == {
        "properties": {
            "note": {
                "type": ["string", "null"],
                "default": None,
                "description": "Optional note.",
            }
        }
    }


def test_constraints_survive_the_collapse():
    """The constrained branch carries the contract; losing it would let the
    model send values the tool rejects at runtime."""
    schema = {
        "anyOf": [{"type": "string", "maxLength": 4000, "minLength": 1}, {"type": "null"}],
    }

    assert compact_tool_schema(schema) == {"type": ["string", "null"], "maxLength": 4000, "minLength": 1}


@pytest.mark.parametrize("constraint", [{"enum": ["before", "after"]}, {"const": "after"}])
def test_nullable_value_constraints_keep_null_valid(constraint):
    schema = {"anyOf": [{"type": "string", **constraint}, {"type": "null"}]}

    compacted = compact_tool_schema(schema)
    validator = Draft202012Validator(compacted)

    assert validator.is_valid(None)
    assert validator.is_valid("after")
    assert not validator.is_valid("during")
    assert not validator.is_valid(1)
    assert compacted == schema


def test_real_unions_are_left_alone():
    """``str | int`` is not a nullable wrapper — rewriting it would change the
    accepted input set."""
    schema = {"anyOf": [{"type": "string"}, {"type": "integer"}]}

    assert compact_tool_schema(schema) == schema


def test_three_branch_optional_union_is_left_alone():
    schema = {"anyOf": [{"type": "string"}, {"type": "integer"}, {"type": "null"}]}

    assert compact_tool_schema(schema) == schema


def test_defaults_and_titles_are_kept():
    """Annotations can be part of the model-facing tool contract."""
    schema = {
        "properties": {
            "blocking": {"type": "boolean", "default": True, "title": "Wait for result"},
            "note": {"type": ["string", "null"], "default": None, "title": "Optional note"},
        }
    }

    assert compact_tool_schema(schema) == schema


def test_enums_descriptions_and_required_are_never_touched():
    schema = {
        "type": "object",
        "description": "Send an email.",
        "properties": {
            "to": {"type": "string", "description": "Recipient."},
            "mode": {"type": "string", "enum": ["draft", "send"]},
        },
        "required": ["to"],
    }

    assert compact_tool_schema(schema) == schema


def test_compaction_reaches_nested_object_and_array_schemas():
    schema = {
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"label": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None}},
                },
            }
        }
    }

    compacted = compact_tool_schema(schema)

    assert compacted["properties"]["items"]["items"]["properties"]["label"] == {
        "type": ["string", "null"],
        "default": None,
    }


@pytest.mark.parametrize(
    "sibling",
    [
        {"type": "object"},
        {"enum": ["value", None]},
        {"allOf": [{"minLength": 1}]},
        {"$ref": "#/definitions/value"},
    ],
)
def test_nullable_union_is_not_collapsed_when_sibling_changes_schema_semantics(sibling):
    schema = {"anyOf": [{"type": "string"}, {"type": "null"}], **sibling}

    assert compact_tool_schema(schema) == schema
