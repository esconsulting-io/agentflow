from __future__ import annotations

import pytest

from framework.tools.jsdoc_tool_parser import (
    JSDocToolParserError,
    _parse_jsdoc_metadata,
    infer_single_export_from_source,
    parse_sandbox_tools_from_source,
    validate_module_name,
)
from framework.tools.sandbox.deno_argv import deno_executable_ready

pytestmark = pytest.mark.unit

requires_deno = pytest.mark.skipif(
    not deno_executable_ready(),
    reason="Deno executable not installed; sandbox tool discovery requires the bundled Deno binary.",
)

_SAMPLE_SOURCE = """
/**
 * @name customer_echo
 * @description Echo a value.
 * @param value - Input value
 * @allowNet {string[]} ["api.example.com"]
 * @integrationDependencies.perplexity required
 */
export async function customer_echo(value) {
  return { value };
}
"""


def test_validate_module_name_accepts_kebab_case() -> None:
    assert validate_module_name("acme-tools") == "acme-tools"


def test_validate_module_name_rejects_uppercase() -> None:
    with pytest.raises(JSDocToolParserError):
        validate_module_name("AcmeTools")


@requires_deno
def test_parse_sandbox_tools_discovers_export_without_tool_tag() -> None:
    tools = parse_sandbox_tools_from_source(_SAMPLE_SOURCE)
    assert len(tools) == 1
    tool = tools[0]
    assert tool.export_name == "customer_echo"
    assert tool.name == "customer_echo"
    assert tool.description == "Echo a value."
    assert tool.network_allowlist == ("api.example.com",)
    assert tool.integration_dependencies_payload() == [
        {"integration_id": "perplexity", "mode": "required"},
    ]
    assert tool.args_schema() == {
        "type": "object",
        "properties": {"value": {"type": "string", "description": "Input value"}},
        "required": ["value"],
    }


@requires_deno
def test_parse_sandbox_tools_discovers_every_exported_function() -> None:
    source = """
export function add_a_number(a, b) {
  return a + b;
}

/** @description Multiply two numbers */
export function multiply(a, b) {
  return a * b;
}
"""
    tools = parse_sandbox_tools_from_source(source)
    assert [tool.export_name for tool in tools] == ["add_a_number", "multiply"]
    assert tools[0].description == "add a number"
    assert tools[1].description == "Multiply two numbers"


@requires_deno
def test_uploaded_typescript_objects_preserve_nested_and_record_argument_types() -> None:
    source = """
export function echo(
  options: { blocking: boolean; label?: string; nested: { count: number }; list: { id: string }[] },
  flags: Record<string, boolean>,
  optionalFlags?: Record<string, { enabled: boolean }>,
) { return { options, flags, optionalFlags }; }
"""
    tool = parse_sandbox_tools_from_source(source)[0]
    assert tool.args_schema() == {
        "type": "object",
        "properties": {
            "options": {
                "type": "object",
                "properties": {
                    "blocking": {"type": "boolean"},
                    "label": {"type": "string"},
                    "nested": {
                        "type": "object",
                        "properties": {"count": {"type": "number"}},
                        "required": ["count"],
                    },
                    "list": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"id": {"type": "string"}},
                            "required": ["id"],
                        },
                    },
                },
                "required": ["blocking", "nested", "list"],
            },
            "flags": {"type": "object", "additionalProperties": {"type": "boolean"}},
            "optionalFlags": {
                "type": "object",
                "additionalProperties": {
                    "type": "object",
                    "properties": {"enabled": {"type": "boolean"}},
                    "required": ["enabled"],
                },
            },
        },
        "required": ["options", "flags"],
    }


def test_parse_jsdoc_metadata_reads_timeline_source_tag() -> None:
    metadata = _parse_jsdoc_metadata(
        {"doc": "Echo", "tags": [{"kind": "unsupported", "value": "@timelineSource emails"}]},
        "customer_echo",
    )
    assert metadata["timeline_source"] == "emails"


@requires_deno
def test_infer_single_export_uses_api_description_fallback() -> None:
    tool = infer_single_export_from_source(
        "export function add_a_number(a, b) { return a + b; }",
        tool_name="add_a_number",
        fallback_description="Add two numbers",
    )
    assert tool.export_name == "add_a_number"
    assert tool.param_names() == ("a", "b")
    assert tool.description == "Add two numbers"


@requires_deno
@pytest.mark.parametrize(
    "tag",
    [
        "@integrationDependencies.integration_id perplexity",
        "@integrationDependencies.mode required",
        "@integration.integration_id perplexity",
        "@integration.mode required",
    ],
)
def test_parse_sandbox_tools_rejects_undocumented_integration_dependency_tags(tag: str) -> None:
    source = f"""
/**
 * @description Echo a value.
 * {tag}
 */
export function customer_echo(value) {{
  return {{ value }};
}}
"""
    with pytest.raises(JSDocToolParserError, match="unsupported JSDoc tag"):
        parse_sandbox_tools_from_source(source)
