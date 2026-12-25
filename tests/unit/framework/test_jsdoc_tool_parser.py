from __future__ import annotations

import pytest

from agentflow_core.tools.jsdoc_tool_parser import (
    JSDocTag,
    JSDocToolParserError,
    infer_single_export_from_source,
    interpret_sandbox_jsdoc_tags,
    parse_sandbox_tools_from_source,
    parsed_tool_from_preview,
    validate_module_name,
)
from agentflow_core.tools.sandbox.discovery_errors import SandboxValidationUnavailable
from tests.fixtures.prerequisites import sugarbun_runtime  # noqa: F401 - pytest fixture

requires_sugarbun = pytest.mark.usefixtures("sugarbun_runtime")

_SAMPLE_SOURCE = """
/**
 * @name customer_echo
 * @description Echo a value.
 * @param value - Input value
 * @allowNet ["api.example.com"]
 * @integrationDependencies.perplexity required
 */
export async function customer_echo(value) {
  return { value };
}
"""


def _allow_net(text: str) -> tuple[str, ...]:
    return interpret_sandbox_jsdoc_tags([JSDocTag("allowNet", text)], "echo").network_allowlist


def test_validate_module_name_accepts_kebab_case() -> None:
    assert validate_module_name("acme-tools") == "acme-tools"


def test_validate_module_name_rejects_uppercase() -> None:
    with pytest.raises(JSDocToolParserError):
        validate_module_name("AcmeTools")


def test_allow_net_reads_bare_json_trimming_hosts_and_deduplicating_before_the_limit() -> None:
    assert _allow_net('[" api.example.com ", "1password.com", "example.xn--p1ai"]') == (
        "api.example.com",
        "1password.com",
        "example.xn--p1ai",
    )
    assert _allow_net(str([f"api{n % 1}.example.com" for n in range(11)]).replace("'", '"')) == ("api0.example.com",)
    assert _allow_net('["metadata.google.internal", "printer.local"]') == ("metadata.google.internal", "printer.local")


def test_allow_net_reads_a_multi_line_json_list() -> None:
    assert _allow_net('[\n"a.example.com",\n"b.example.com"\n]') == ("a.example.com", "b.example.com")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('{string[]} ["api.example.com"]', "must be a JSON string array"),
        ("api.example.com", "must be a JSON string array"),
        ("api.example.com, other.example.com", "must be a JSON string array"),
        ("", "lists no hosts"),
        ("[]", "lists no hosts"),
        ('["https://api.example.com"]', "must be hostnames, not URLs"),
        ('["api.example.com/v1"]', "must be hostnames, not URLs"),
        ('["api.example.com:8443"]', "must be hostnames, not URLs"),
        ('["api.example.com."]', "invalid host"),
        ('["10.0.0.1"]', "invalid host"),
        ('["localhost"]', "invalid host"),
        ('["api.example.com"', "invalid @allowNet JSON"),
        ("[1]", "must be a string array"),
        (str([f"h{n}.example.com" for n in range(11)]).replace("'", '"'), "more than 10 entries"),
    ],
)
def test_allow_net_rejects_values_outside_the_bare_hostname_json_contract(text: str, message: str) -> None:
    with pytest.raises(JSDocToolParserError, match=message):
        _allow_net(text)


def test_allow_net_may_appear_only_once() -> None:
    with pytest.raises(JSDocToolParserError, match="declares @allowNet more than once"):
        interpret_sandbox_jsdoc_tags(
            [JSDocTag("allowNet", '["a.example.com"]'), JSDocTag("allowNet", '["b.example.com"]')],
            "echo",
        )


@pytest.mark.parametrize(("text", "required"), [("", True), ("true", True), ("false", False)])
def test_require_approval_bare_tag_requires_approval(text: str, required: bool) -> None:
    assert interpret_sandbox_jsdoc_tags([JSDocTag("requireApproval", text)], "echo").require_approval is required


@pytest.mark.parametrize("text", ["yes", "TRUE", "True", "False", "1"])
def test_require_approval_rejects_anything_but_bare_true_or_false(text: str) -> None:
    with pytest.raises(JSDocToolParserError, match="@requireApproval must be empty, true, or false"):
        interpret_sandbox_jsdoc_tags([JSDocTag("requireApproval", text)], "echo")


def test_tags_split_on_commas_only() -> None:
    metadata = interpret_sandbox_jsdoc_tags([JSDocTag("tags", "read only, crm,,crm")], "echo")
    assert metadata.tags == ("read only", "crm")


def test_group_timeline_source_and_dependencies_are_read_from_raw_tags() -> None:
    metadata = interpret_sandbox_jsdoc_tags(
        [
            JSDocTag("group", "Sales"),
            JSDocTag("timelineSource", "emails"),
            JSDocTag("integrationDependencies.perplexity", "required"),
        ],
        "echo",
    )
    assert metadata.group == "Sales"
    assert metadata.timeline_source == "emails"
    assert [(dep.integration_id, dep.mode.value) for dep in metadata.integration_dependencies] == [
        ("perplexity", "required")
    ]


def test_removed_source_type_tag_is_rejected() -> None:
    with pytest.raises(JSDocToolParserError, match="rename it to @timelineSource"):
        interpret_sandbox_jsdoc_tags([JSDocTag("sourceType", "emails")], "echo")


@requires_sugarbun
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


@requires_sugarbun
def test_discovery_reads_multi_line_allow_net_and_comma_only_tags() -> None:
    source = """
/**
 * Look things up.
 * @allowNet [
 *   "a.example.com",
 *   "b.example.com"
 * ]
 * @tags read only, crm
 * @requireApproval
 */
export function lookup(query: string) { return query; }
"""
    tool = parse_sandbox_tools_from_source(source)[0]
    assert tool.network_allowlist == ("a.example.com", "b.example.com")
    assert tool.tags == ("read only", "crm")
    assert tool.require_approval is True


@requires_sugarbun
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


@requires_sugarbun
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


@requires_sugarbun
def test_schema_follows_the_typescript_signature() -> None:
    source = """
export function shapes(
  a: Array<string>,
  b: (number),
  c: Record<"x" | "y", number>,
  d: { [k: string]: boolean },
  e = 3,
  f = [1],
) { return a; }
"""
    assert parse_sandbox_tools_from_source(source)[0].args_schema() == {
        "type": "object",
        "properties": {
            "a": {"type": "array", "items": {"type": "string"}},
            "b": {"type": "number"},
            "c": {"type": "object", "additionalProperties": {"type": "number"}},
            "d": {"type": "object", "additionalProperties": {"type": "boolean"}},
            "e": {"type": "number"},
            "f": {"type": "array", "items": {"type": "number"}},
        },
        "required": ["a", "b", "c", "d"],
    }


@requires_sugarbun
@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("export default function (a) { return a; }", "export default is not supported"),
        (
            "export function f(a: string): string;\nexport function f(a: any) { return a; }",
            "exported function f is overloaded",
        ),
        ("export declare function f(a: string): string;", "export declare function f has no implementation"),
        ("export function f({ a }) { return a; }", "parameter 1 of f is destructured"),
        ("export function f(a, [b]) { return a; }", "parameter 2 of f is destructured"),
        (
            "export function f(a) { return a +; }",
            r"JavaScript syntax error at line 1, column \d+: .+ Correct the function",
        ),
        ("const a = 1;", "No exported functions found in source"),
        ("/** @name x */\nexport function a() {}\n/** @name x */\nexport function b() {}", "Duplicate tool name 'x'"),
        ("export function f(...a) { return a; }", "f has a rest parameter"),
        ("export function f($x) { return $x; }", "Tool 'f' has an invalid parameter name '\\$x'"),
        ("/** @name 9bad */\nexport function f() {}", "Invalid tool name '9bad' for export 'f'"),
    ],
)
def test_discovery_rejects_exports_tools_cannot_call(source: str, message: str) -> None:
    with pytest.raises(JSDocToolParserError, match=message):
        parse_sandbox_tools_from_source(source)


@requires_sugarbun
def test_infer_single_export_uses_api_description_fallback() -> None:
    tool = infer_single_export_from_source(
        "export function add_a_number(a, b) { return a + b; }",
        tool_name="add_a_number",
        fallback_description="Add two numbers",
    )
    assert tool.export_name == "add_a_number"
    assert tool.param_names() == ("a", "b")
    assert tool.description == "Add two numbers"


_SUGARBUN_PREVIEW = {
    "export_name": "customer_echo",
    "name": "customer_echo",
    "description": "Echo a value.",
    "args_schema": {
        "type": "object",
        "properties": {"value": {"type": "string", "description": "Input value"}, "count": {"type": "number"}},
        "required": ["value"],
    },
    "param_names": ["value", "count"],
    "jsdoc_tags": [
        {"name": "param", "text": "value Input value"},
        {"name": "allowNet", "text": '[\n" api.example.com "\n]'},
        {"name": "requireApproval", "text": ""},
        {"name": "tags", "text": "read only, crm"},
        {"name": "integrationDependencies.perplexity", "text": "required"},
    ],
    "line": 3,
}


def test_inspect_code_facts_and_raw_tags_become_the_tool_contract() -> None:
    tool = parsed_tool_from_preview(_SUGARBUN_PREVIEW)

    assert tool.param_names() == ("value", "count")
    assert tool.args_schema() == _SUGARBUN_PREVIEW["args_schema"]
    assert tool.param_descriptions() == {"value": "Input value"}
    assert tool.network_allowlist == ("api.example.com",)
    assert tool.require_approval is True
    assert tool.tags == ("read only", "crm")
    assert tool.integration_dependencies_payload() == [{"integration_id": "perplexity", "mode": "required"}]


def test_a_preview_whose_params_do_not_match_its_schema_is_rejected() -> None:
    preview = {**_SUGARBUN_PREVIEW, "param_names": ["value"]}

    with pytest.raises(JSDocToolParserError, match="invalid tool preview"):
        parsed_tool_from_preview(preview)


@requires_sugarbun
def test_discovery_resolves_the_sdk_import_without_executing_source() -> None:
    source = (
        'import { integration } from "@agentflow/sandbox";\n'
        'const label: string = 123; throw new Error("Source must not execute during discovery");\n'
        "/** Echo a value. */\n"
        "export async function customer_echo(value) { debugger; return { value, label, integration }; }\n"
    )
    assert [tool.name for tool in parse_sandbox_tools_from_source(source, filename="module.ts")] == ["customer_echo"]


def test_missing_sugarbun_cli_is_reported_as_retryable_unavailability(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SUGARBUN_CLI", "/missing/sugarbun")
    with pytest.raises(SandboxValidationUnavailable, match="retry"):
        parse_sandbox_tools_from_source("export function add(a) { return a; }")
