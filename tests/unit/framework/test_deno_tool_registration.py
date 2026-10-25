from __future__ import annotations

from pydantic import ValidationError
import pytest

from app.endpoints.shared import IntegrationDependencyRequest, ToolRegistrationRequest
from framework.tools.sandbox.deno_argv import deno_executable_ready
from framework.tools.sandbox.registration import (
    DenoToolRegistrationError,
    resolve_deno_tool_registration,
)

pytestmark = pytest.mark.unit

requires_deno = pytest.mark.skipif(
    not deno_executable_ready(),
    reason="Deno executable not installed; sandbox tool discovery requires the bundled Deno binary.",
)

_ADD_SOURCE = """
/**
 * @description Add two numbers
 * @param a - First addend
 * @param b - Second addend
 */
export function add_a_number(a, b) {
  return a + b;
}
"""


@requires_deno
def test_resolve_deno_tool_registration_infers_positional_contract() -> None:
    resolved = resolve_deno_tool_registration(
        name="add_a_number",
        description="Add two numbers",
        function_code=_ADD_SOURCE,
    )

    assert resolved.sandbox_mode == "deno"
    assert resolved.export_name == "add_a_number"
    assert resolved.param_names == ["a", "b"]
    assert resolved.args_schema["required"] == ["a", "b"]
    assert resolved.supports_async is False


@requires_deno
def test_resolve_deno_tool_registration_honors_explicit_args_schema() -> None:
    explicit_schema = {
        "type": "object",
        "properties": {
            "b": {"type": "string", "description": "Operand B", "minLength": 1},
            "a": {"type": "string", "description": "Operand A", "minLength": 1},
        },
        "required": ["b", "a"],
        "additionalProperties": False,
    }
    resolved = resolve_deno_tool_registration(
        name="add_a_number",
        description="Add two numbers",
        function_code=_ADD_SOURCE,
        args_schema=explicit_schema,
    )

    assert resolved.args_schema == explicit_schema


@requires_deno
def test_resolve_deno_tool_registration_rejects_schema_parameter_drift() -> None:
    with pytest.raises(DenoToolRegistrationError, match="args_schema"):
        resolve_deno_tool_registration(
            name="add_a_number",
            description="Add two numbers",
            function_code=_ADD_SOURCE,
            args_schema={"type": "object", "properties": {"a": {"type": "number"}}},
        )


@requires_deno
def test_resolve_deno_tool_registration_rejects_parameter_name_drift() -> None:
    with pytest.raises(DenoToolRegistrationError, match="properties must match"):
        resolve_deno_tool_registration(
            name="add_a_number",
            description="Add two numbers",
            function_code=_ADD_SOURCE,
            args_schema={
                "type": "object",
                "properties": {
                    "first": {"type": "string"},
                    "b": {"type": "string"},
                },
                "required": ["first", "b"],
            },
        )


@requires_deno
def test_resolve_deno_tool_registration_rejects_param_order_drift() -> None:
    with pytest.raises(DenoToolRegistrationError, match="declaration order"):
        resolve_deno_tool_registration(
            name="add_a_number",
            description="Add two numbers",
            function_code=_ADD_SOURCE,
            param_names=["b", "a"],
        )


@requires_deno
def test_resolve_deno_tool_registration_rejects_python_with_deno_mode() -> None:
    with pytest.raises(DenoToolRegistrationError, match="JavaScript/TypeScript"):
        resolve_deno_tool_registration(
            name="legacy_tool",
            description="Legacy",
            function_code="def legacy_tool() -> dict:\n    return {'ok': True}\n",
            sandbox_mode="deno",
        )


def test_resolve_deno_tool_registration_rejects_legacy_sandbox_modes() -> None:
    with pytest.raises(DenoToolRegistrationError, match="use 'deno'"):
        resolve_deno_tool_registration(
            name="legacy_tool",
            description="Legacy",
            function_code=_ADD_SOURCE,
            sandbox_mode="auto",
        )


def test_tool_registration_request_accepts_deno_fields() -> None:
    request = ToolRegistrationRequest(
        name="add_a_number",
        description="Add two numbers",
        function_code=_ADD_SOURCE,
        sandbox_mode="deno",
        export_name="add_a_number",
        param_names=["a", "b"],
        network_allowlist=["api.example.com"],
        integration_dependencies=[
            IntegrationDependencyRequest(integration_id="perplexity", mode="required"),
        ],
    )

    assert request.sandbox_mode == "deno"
    assert request.param_names == ["a", "b"]


def test_tool_registration_request_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        ToolRegistrationRequest(
            name="add_a_number",
            description="Add two numbers",
            function_code=_ADD_SOURCE,
            manifest={"toolkit_id": "legacy"},
        )


@requires_deno
def test_resolve_tool_registration_runtime_for_inline_js() -> None:
    from app.endpoints.management import _resolve_tool_registration_runtime

    request = ToolRegistrationRequest(
        name="add_a_number",
        description="Add two numbers",
        function_code="export function add_a_number(a, b) { return a + b; }",
    )
    resolved = _resolve_tool_registration_runtime(request)

    assert resolved["sandbox_mode"] == "deno"
    assert resolved["export_name"] == "add_a_number"
    assert resolved["param_names"] == ["a", "b"]
    assert resolved["args_schema"]["required"] == ["a", "b"]


def test_resolve_tool_registration_runtime_rejects_provider_shaped_integration_dependencies() -> None:
    from fastapi import HTTPException

    from app.endpoints.management import _resolve_tool_registration_runtime

    request = ToolRegistrationRequest(
        name="add_a_number",
        description="Add two numbers",
        function_code="export function add_a_number(a, b) { return a + b; }",
        integration_dependencies=[{"provider_id": "perplexity", "capability": "web_search"}],
    )

    with pytest.raises(HTTPException) as exc_info:
        _resolve_tool_registration_runtime(request)

    assert exc_info.value.status_code == 422
    detail = exc_info.value.detail
    assert "optional" in detail
    assert "omit them" in detail
    assert "provider-style entry" in detail
    assert "toolkit-style entries" in detail


def test_integration_dependencies_payload_translates_validation_error_to_422() -> None:
    from fastapi import HTTPException

    from app.endpoints.management import _integration_dependencies_payload

    with pytest.raises(HTTPException) as exc_info:
        _integration_dependencies_payload([{"integration_id": "slack", "mode": "bogus"}])

    assert exc_info.value.status_code == 422
    assert "Invalid integration_dependencies for JavaScript tools" in exc_info.value.detail


@requires_deno
@pytest.mark.parametrize("reference", ["3612cdfe-9e6c-4396-97ef-499012fc1974", "customer_api"])
def test_custom_api_example_preserves_declared_dependency_and_network(reference) -> None:
    source = """
import { integration } from "@agentflow/sandbox";
/**
 * @tool
 * @name call_api
 * @description Call the saved API.
 * @integrationDependencies.3612cdfe-9e6c-4396-97ef-499012fc1974 required
 * @allowNet api.example.com
 */
export async function call_api() {
  const connection = await integration.credential("3612cdfe-9e6c-4396-97ef-499012fc1974");
  const response = await fetch(connection.base_url + "/endpoint", {
    headers: { [connection.auth_header_name]: connection.api_key },
  });
  if (!response.ok) throw new Error(`API returned HTTP ${response.status}`);
  return await response.json();
}
"""
    source = source.replace("3612cdfe-9e6c-4396-97ef-499012fc1974", reference)
    resolved = resolve_deno_tool_registration(
        name="call_api",
        description="Call the saved API.",
        function_code=source,
        sandbox_mode="deno",
        args_schema={"type": "object", "properties": {}},
    )
    assert resolved.integration_dependencies == [{"integration_id": reference, "mode": "required"}]
    assert resolved.network_allowlist == ["api.example.com"]
    assert resolved.supports_async is False


@requires_deno
def test_background_execution_requires_explicit_registration_capability() -> None:
    resolved = resolve_deno_tool_registration(
        name="add_a_number",
        description="Add two numbers",
        function_code=_ADD_SOURCE,
        supports_async=True,
    )
    assert resolved.supports_async is True
