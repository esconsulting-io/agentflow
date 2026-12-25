"""Customer toolkit discovery and execution on the real SugarBun CLI.

Several cases pin failures of the retired Deno runner that must not return: a ``console.log`` that
corrupted the JSON-line protocol, a diagnostic burst that filled an unread pipe until a valid call timed out,
a ``BigInt`` result that killed the daemon, a hung tool that was never killed, and regex import checks that
misread string literals and missed ``require``.
"""

from __future__ import annotations

import ipaddress
import os
import socket
from typing import Any
from uuid import uuid4

import pytest

from agentflow_core.models.executable import EventType
from agentflow_core.models.tool_data import ToolData
from agentflow_core.tenant_scope import current_tenant_id
from agentflow_core.tools.customer_toolkit_service import CustomerToolkitError, preview_customer_toolkit_source
from agentflow_core.tools.jsdoc_tool_parser import JSDocToolParserError, parse_sandbox_tools_from_source
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.sandbox.probe import probe_sandbox_runner
from agentflow_core.tools.sandbox.sugarbun_pool import get_sugarbun_worker_pool, shutdown_sugarbun_worker_pool
from agentflow_core.tools.tool_service import tool_runtime_from_data
from tests.fixtures.prerequisites import sugarbun_runtime  # noqa: F401 - pytest fixture

pytestmark = pytest.mark.usefixtures("sugarbun_runtime")

_PRIVATE_PROBE_HOST_ENV = "AGENTFLOW_TEST_PRIVATE_PROBE_HOST"

_TOOLKIT = """
import { integration } from "@agentflow/sandbox";

/**
 * Add two numbers.
 * @param a First addend
 * @param b Second addend
 * @tags math, read only
 */
export function add(a: number, b = 3) {
  console.log("this line used to corrupt the Deno protocol");
  return a + b;
}

/** Write far more diagnostics than a pipe buffer or the stderr cap holds, then answer. */
export function chatty(lines: number) {
  const line = "x".repeat(1023);
  for (let i = 0; i < lines; i++) console.error(line);
  return lines;
}

/** Return a BigInt, which is not JSON. */
export function big() {
  return 10n;
}

/** Never finish. */
export function hang() {
  while (true) {}
}

/** Throw a typed error. */
export function boom() {
  throw new TypeError("bad thing");
}

/** Return nothing. */
export function nothing() {}

/**
 * Fetch a host the tool did not declare.
 * @allowNet ["api.example.com"]
 */
export async function undeclared_fetch() {
  const response = await fetch("https://other.example.com/");
  return response.status;
}

/**
 * Fetch a declared host that resolves to a private address.
 * @allowNet ["sandbox-probe.internal"]
 */
export async function private_name() {
  try {
    await fetch("https://sandbox-probe.internal/");
    return "fetched";
  } catch (error) {
    return (error as Error).message;
  }
}

/**
 * Read a declared credential.
 * @integrationDependencies.perplexity required
 */
export async function read_credential() {
  return await integration.client("perplexity").get("/v1/models");
}
"""


@pytest.fixture
def sandbox_tenant():
    tenant_token = current_tenant_id.set(f"qa-sugarbun-{uuid4()}")
    yield
    current_tenant_id.reset(tenant_token)


def _toolkit_tool(export_name: str, *, execution_timeout: float = 10.0):
    discovered = {tool.export_name: tool for tool in parse_sandbox_tools_from_source(_TOOLKIT)}
    spec = discovered[export_name]
    return tool_runtime_from_data(
        ToolData(
            is_public=True,
            id=str(uuid4()),
            name=spec.name,
            description=spec.description,
            function_code=_TOOLKIT,
            source="toolkit",
            configuration={
                "secure_execution": True,
                "sandbox_mode": "sugarbun",
                "export_name": spec.export_name,
                "param_names": list(spec.param_names()),
                "args_schema": spec.args_schema(),
                "network_allowlist": list(spec.network_allowlist),
                "integration_dependencies": spec.integration_dependencies_payload(),
                "execution_timeout": execution_timeout,
            },
        )
    )


async def _run(tool, arguments: dict[str, Any]) -> tuple[Any, list[Any]]:
    runtime = build_tool_runtime_context(call_id=str(uuid4()), tenant_id=current_tenant_id.get())
    events = [event async for event in tool.run(input=arguments, runtime=runtime, stream=False)]
    errors = [event.content for event in events if event.type == EventType.ERROR]
    result = events[-1].content.get("result") if not errors else None
    return result, errors


def _error_text(errors: list[Any]) -> str:
    return " ".join(str(error) for error in errors)


def test_toolkit_preview_reports_every_export_with_interpreted_tags(sandbox_tenant) -> None:
    preview = preview_customer_toolkit_source(_TOOLKIT, module_name="runtime")
    by_name = {tool["name"]: tool for tool in preview["tools"]}
    assert list(by_name) == [
        "add",
        "chatty",
        "big",
        "hang",
        "boom",
        "nothing",
        "undeclared_fetch",
        "private_name",
        "read_credential",
    ]
    assert by_name["add"]["args_schema"] == {
        "type": "object",
        "properties": {
            "a": {"type": "number", "description": "First addend"},
            "b": {"type": "number", "description": "Second addend"},
        },
        "required": ["a"],
    }
    assert by_name["add"]["tags"] == ["math", "read only"]
    assert by_name["undeclared_fetch"]["network_allowlist"] == ["api.example.com"]
    assert by_name["read_credential"]["integration_dependencies"] == [
        {"integration_id": "perplexity", "mode": "required"}
    ]


async def test_console_output_does_not_corrupt_the_result_and_args_map_by_param_names(sandbox_tenant) -> None:
    tool = _toolkit_tool("add")
    try:
        assert await _run(tool, {"a": 1}) == (4, [])
        assert await _run(tool, {"a": 1, "b": 10}) == (11, [])
    finally:
        await shutdown_sugarbun_worker_pool()


async def test_a_diagnostic_burst_does_not_block_the_result_or_the_next_call(sandbox_tenant) -> None:
    chatty = _toolkit_tool("chatty")
    try:
        assert await _run(chatty, {"lines": 4096}) == (4096, [])
        assert await _run(chatty, {"lines": 4096}) == (4096, [])
        assert get_sugarbun_worker_pool().worker_count == 1
    finally:
        await shutdown_sugarbun_worker_pool()


async def test_bigint_result_fails_the_call_without_killing_the_worker(sandbox_tenant) -> None:
    big, add = _toolkit_tool("big"), _toolkit_tool("add")
    try:
        result, errors = await _run(big, {})
        assert result is None
        assert "Secure execution failed: TypeError: the tool returned a bigint, which is not JSON" in _error_text(
            errors
        )
        assert await _run(add, {"a": 2}) == (5, [])
        assert get_sugarbun_worker_pool().worker_count == 1
    finally:
        await shutdown_sugarbun_worker_pool()


async def test_hung_tool_is_killed_at_its_timeout_and_reported_as_timeout(sandbox_tenant) -> None:
    hang, add = _toolkit_tool("hang", execution_timeout=1.0), _toolkit_tool("add")
    try:
        result, errors = await _run(hang, {})
        assert result is None
        assert "TIMEOUT" in _error_text(errors)
        assert "timed out after 1.0 seconds" in _error_text(errors)
        pool = get_sugarbun_worker_pool()
        assert pool.worker_count == 0
        assert await _run(add, {"a": 1}) == (4, [])
    finally:
        await shutdown_sugarbun_worker_pool()


async def test_guest_errors_carry_the_message_without_a_stack(sandbox_tenant) -> None:
    try:
        result, errors = await _run(_toolkit_tool("boom"), {})
        text = _error_text(errors)
        assert result is None
        assert "Secure execution failed: TypeError: bad thing" in text
        assert " at " not in text
        assert "toolkit.ts:" not in text
    finally:
        await shutdown_sugarbun_worker_pool()


async def test_void_tool_returns_none(sandbox_tenant) -> None:
    try:
        assert await _run(_toolkit_tool("nothing"), {}) == (None, [])
    finally:
        await shutdown_sugarbun_worker_pool()


async def test_fetch_is_limited_to_the_tools_declared_hosts(sandbox_tenant) -> None:
    try:
        result, errors = await _run(_toolkit_tool("undeclared_fetch"), {})
        assert result is None
        # The host's http.request owns egress and applies the tool's declared hosts.
        assert "Sandbox HTTP requires an allowlisted HTTP(S) destination" in _error_text(errors)
    finally:
        await shutdown_sugarbun_worker_pool()


async def test_a_declared_host_that_resolves_to_a_private_address_is_refused(sandbox_tenant) -> None:
    probe_host = os.environ.get(_PRIVATE_PROBE_HOST_ENV)
    if probe_host is None:
        pytest.skip(f"{_PRIVATE_PROBE_HOST_ENV} is not set; CI maps sandbox-probe.internal to 10.0.0.1")
    assert probe_host == "sandbox-probe.internal"
    resolved = {info[4][0] for info in socket.getaddrinfo(probe_host, 443)}
    assert resolved and all(ipaddress.ip_address(address).is_private for address in resolved), resolved
    tool = _toolkit_tool("private_name")
    assert tool.runtime_configuration["network_allowlist"] == ["sandbox-probe.internal"]
    try:
        result, errors = await _run(tool, {})
        assert errors == []
        # The host resolves the declared name itself and refuses a private address before connecting.
        assert "URL host resolves to a non-public address" in result
    finally:
        await shutdown_sugarbun_worker_pool()


async def test_undeclared_credential_is_refused_by_the_host(sandbox_tenant) -> None:
    tool = _toolkit_tool("read_credential")
    tool.runtime_configuration["integration_dependencies"] = []
    try:
        result, errors = await _run(tool, {})
        assert result is None
        assert "has not declared integration dependency 'perplexity'" in _error_text(errors)
    finally:
        await shutdown_sugarbun_worker_pool()


async def test_changed_parameters_are_refused_until_the_toolkit_is_reimported(sandbox_tenant) -> None:
    tool = _toolkit_tool("add")
    tool.runtime_configuration["param_names"] = ["b", "a"]
    try:
        result, errors = await _run(tool, {"a": 1, "b": 2})
        assert result is None
        assert "parameters changed since it was registered" in _error_text(errors)
    finally:
        await shutdown_sugarbun_worker_pool()


def test_string_literals_are_not_imports(sandbox_tenant) -> None:
    tools = parse_sandbox_tools_from_source("export function quote() { return 'copied from \"lodash\"'; }")
    assert [tool.name for tool in tools] == ["quote"]


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ('const x = require("lodash");\nexport function f() { return x; }', r"require\(\) is not allowed"),
        ('import x = require("npm:lodash");\nexport function f() { return x; }', "disallowed external import"),
        ('import x from "lodash";\nexport function f() { return x; }', "disallowed external import 'lodash'"),
        (
            'import x from "@agentflow/sandbox/internal";\nexport function f() { return x; }',
            "disallowed external import '@agentflow/sandbox/internal'",
        ),
        ('import "./other.ts";\nexport function f() {}', "Toolkit bundle failed: Could not resolve './other.ts'"),
        ("export function f($x) { return $x; }", r"Tool 'f' has an invalid parameter name '\$x'"),
    ],
)
def test_imports_and_parameters_are_checked_on_the_syntax_tree(sandbox_tenant, source: str, message: str) -> None:
    with pytest.raises(JSDocToolParserError, match=message):
        parse_sandbox_tools_from_source(source)


def test_toolkit_validation_reports_a_tsx_module_as_unsupported(sandbox_tenant) -> None:
    with pytest.raises(CustomerToolkitError, match=r"cannot use \.tsx"):
        preview_customer_toolkit_source("export function f() {}", module_name="tsx", filename="module.tsx")


@pytest.mark.parametrize("declaration", ["", 'import type { integration } from "@agentflow/sandbox";\n'])
async def test_sdk_used_without_a_runtime_import_fails_when_called(sandbox_tenant, declaration: str) -> None:
    # inspect has no scope analysis, so validation accepts this; the call fails with a clear error instead.
    source = declaration + 'export async function lookup() { return integration.client("qa_api").get("/"); }'
    tool = tool_runtime_from_data(
        ToolData(
            is_public=True,
            id=str(uuid4()),
            name="lookup",
            description="Use the SDK without importing it.",
            function_code=source,
            source="toolkit",
            configuration={
                "secure_execution": True,
                "sandbox_mode": "sugarbun",
                "export_name": "lookup",
                "param_names": [],
                "args_schema": {"type": "object", "properties": {}},
            },
        )
    )
    try:
        result, errors = await _run(tool, {})
        assert result is None
        assert "Secure execution failed: ReferenceError: Can't find variable: integration" in _error_text(errors)
    finally:
        await shutdown_sugarbun_worker_pool()


def test_probe_reports_the_engine_and_memory_cap(sandbox_tenant) -> None:
    probe = probe_sandbox_runner()
    assert probe.ready is True, probe.error
    assert probe.mode == "sugarbun"
    assert probe.memory_limit in {"cgroup", "watchdog"}
