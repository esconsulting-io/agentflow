from __future__ import annotations

import pytest

from framework.tools.jsdoc_tool_parser import (
    JSDocToolParserError,
    infer_single_export_from_source,
    parse_sandbox_tools_from_source,
    validate_module_name,
)

pytestmark = pytest.mark.unit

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


def test_infer_single_export_uses_api_description_fallback() -> None:
    tool = infer_single_export_from_source(
        "export function add_a_number(a, b) { return a + b; }",
        tool_name="add_a_number",
        fallback_description="Add two numbers",
    )
    assert tool.export_name == "add_a_number"
    assert tool.param_names() == ("a", "b")
    assert tool.description == "Add two numbers"
