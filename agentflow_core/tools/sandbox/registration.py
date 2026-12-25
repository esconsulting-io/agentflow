"""Validate SDK/API JavaScript tool registration requests."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any, Literal

from jsonschema import Draft202012Validator, SchemaError

from agentflow_core.security.redaction import redact_text
from agentflow_core.tools.jsdoc_tool_parser import (
    JSDocToolParserError,
    infer_single_export_from_source,
)


class SandboxToolRegistrationError(ValueError):
    """Raised when a JavaScript tool registration request is invalid."""

    def __init__(
        self,
        message: str,
        *,
        failure_code: str = "registration_failed",
        safe_message: str | None = None,
        field: str = "function_code",
    ):
        super().__init__(message)
        self.field = field
        self.failure_code = failure_code
        self.safe_message = safe_message or "The generated code could not pass the JavaScript tool registration checks."


class SandboxToolInputMismatchError(SandboxToolRegistrationError):
    """Input-contract feedback constructed without source or discovery diagnostics."""

    def __init__(
        self,
        failure_code: Literal["parameter_names_mismatch", "required_inputs_mismatch"],
        declared: list[str],
        inferred: list[str],
    ) -> None:
        self.failure_code = failure_code
        declared_names = _diagnostic_input_names(declared)
        inferred_names = _diagnostic_input_names(inferred)
        if failure_code == "parameter_names_mismatch":
            summary = "args_schema properties must match the JavaScript function parameters"
            self.safe_message = (
                "The input names do not match the function signature. "
                f"Declared inputs: {declared_names}. Function parameters: {inferred_names}. "
                "Use one named parameter per top-level input; do not wrap or destructure flat inputs."
            )
        else:
            summary = "args_schema required parameters must match the JavaScript function signature"
            self.safe_message = (
                "Required inputs do not match the function signature. "
                f"Input rules require: {declared_names}. Function requires: {inferred_names}. "
                "Preserve the intended required inputs. Optional parameters need JavaScript defaults or TypeScript "
                "optional markers; required parameters must have neither."
            )
        super().__init__(
            f"{summary}. {self.safe_message}",
            failure_code=failure_code,
            safe_message=self.safe_message,
            field="args_schema",
        )


def _diagnostic_input_names(names: list[str]) -> str:
    # Schema keys are untrusted: expose only bounded identifiers, never paths,
    # arbitrary text, defaults, or credential-shaped values.
    visible = [name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name) else "[non-identifier]" for name in names]
    rendered = json.dumps(sorted(visible)[:16])
    if len(visible) > 16:
        rendered += f" ({len(visible) - 16} more inputs omitted)"
    return redact_text(rendered, max_chars=512)


@dataclass(frozen=True)
class ResolvedSandboxToolRegistration:
    sandbox_mode: str
    export_name: str
    param_names: list[str]
    args_schema: dict[str, Any]
    param_descriptions: dict[str, str]
    integration_dependencies: list[dict[str, str]]
    network_allowlist: list[str]
    supports_async: bool


def resolve_sandbox_tool_registration(
    *,
    name: str,
    description: str,
    function_code: str,
    sandbox_mode: str = "sugarbun",
    export_name: str | None = None,
    param_names: list[str] | None = None,
    args_schema: dict[str, Any] | None = None,
    param_descriptions: dict[str, str] | None = None,
    integration_dependencies: list[dict[str, str]] | None = None,
    network_allowlist: list[str] | None = None,
    supports_async: bool = False,
    single_export: bool = False,
) -> ResolvedSandboxToolRegistration:
    """Resolve explicit API fields against the exported JavaScript function."""
    if sandbox_mode != "sugarbun":
        raise SandboxToolRegistrationError(
            f"Unsupported sandbox_mode {sandbox_mode!r}; use 'sugarbun'",
            failure_code="unsupported_sandbox_mode",
            field="sandbox_mode",
            safe_message="sandbox_mode must be sugarbun.",
        )

    try:
        inferred = infer_single_export_from_source(
            function_code, tool_name=name, fallback_description=description, single_export=single_export
        )
    except JSDocToolParserError as exc:
        raise SandboxToolRegistrationError(
            f"function_code must be valid JavaScript/TypeScript: {exc}",
            failure_code=exc.failure_code,
            safe_message=(
                "function_code imports must use the supported @agentflow/sandbox SDK or bundled relative files; "
                "external imports are not allowed."
                if exc.failure_code == "import_policy"
                else "function_code must be valid JavaScript/TypeScript with exactly one named exported tool function. "
                "Check syntax, export declarations and JSDoc parameter, integration and network annotations."
            ),
        ) from exc

    resolved_export = export_name or inferred.export_name
    if export_name and export_name != inferred.export_name:
        raise SandboxToolRegistrationError(
            f"export_name {export_name!r} does not match exported function {inferred.export_name!r}",
            failure_code="export_name_mismatch",
            field="export_name",
            safe_message="export_name must match the exported function name.",
        )
    if name != inferred.name and name != inferred.export_name:
        raise SandboxToolRegistrationError(
            f"tool name {name!r} does not match exported function {inferred.export_name!r}",
            failure_code="tool_name_mismatch",
            field="name",
            safe_message="name must match the exported function name.",
        )

    inferred_param_names = inferred.param_names()
    resolved_param_names = list(inferred_param_names if param_names is None else param_names)
    if resolved_param_names != list(inferred_param_names):
        raise SandboxToolRegistrationError(
            "param_names must match the JavaScript function parameters in declaration order",
            failure_code="parameter_order_mismatch",
            field="param_names",
            safe_message="param_names must match the function parameters in declaration order.",
        )
    inferred_schema = inferred.args_schema()
    resolved_schema = inferred_schema if args_schema is None else args_schema
    if args_schema is not None:
        _validate_args_schema_contract(args_schema, inferred_schema, inferred_param_names)

    api_param_descriptions = dict(param_descriptions or {})
    inferred_param_descriptions = inferred.param_descriptions()
    merged_param_descriptions = {**inferred_param_descriptions, **api_param_descriptions}

    api_integration_deps = list(integration_dependencies or [])
    inferred_integration_deps = inferred.integration_dependencies_payload()
    if api_integration_deps and inferred_integration_deps and api_integration_deps != inferred_integration_deps:
        raise SandboxToolRegistrationError(
            "integration_dependencies conflicts with JSDoc-derived dependencies",
            failure_code="integration_dependencies_mismatch",
            field="integration_dependencies",
            safe_message="integration_dependencies must match the function's JSDoc integration declarations.",
        )
    resolved_integration_deps = api_integration_deps or inferred_integration_deps

    api_network = list(network_allowlist or [])
    inferred_network = list(inferred.network_allowlist)
    if api_network and inferred_network and api_network != inferred_network:
        raise SandboxToolRegistrationError(
            "network_allowlist conflicts with JSDoc-derived @allowNet hosts",
            failure_code="network_allowlist_mismatch",
            field="network_allowlist",
            safe_message="network_allowlist must match the function's JSDoc @allowNet hosts.",
        )
    resolved_network = api_network or inferred_network

    return ResolvedSandboxToolRegistration(
        sandbox_mode="sugarbun",
        export_name=resolved_export,
        param_names=resolved_param_names,
        args_schema=resolved_schema,
        param_descriptions=merged_param_descriptions,
        integration_dependencies=resolved_integration_deps,
        network_allowlist=resolved_network,
        # JavaScript async controls Promise completion, not permission to run the tool as a background job.
        supports_async=supports_async,
    )


def _validate_args_schema_contract(
    args_schema: dict[str, Any],
    inferred_schema: dict[str, Any],
    parameter_names: tuple[str, ...],
) -> None:
    try:
        Draft202012Validator.check_schema(args_schema)
    except SchemaError as exc:
        path = ".".join(str(part) for part in exc.path)
        raise SandboxToolRegistrationError(
            f"args_schema {path}: {exc.message}",
            failure_code="invalid_schema",
            field="args_schema",
            safe_message="args_schema must be valid JSON Schema. Check property types and constraint values.",
        ) from exc
    if args_schema.get("type") != "object":
        raise SandboxToolRegistrationError(
            "args_schema.type must be 'object'",
            failure_code="invalid_schema",
            field="args_schema",
            safe_message="args_schema.type must be object.",
        )
    properties = args_schema.get("properties")
    if not isinstance(properties, dict):
        raise SandboxToolRegistrationError(
            "args_schema must describe the exported function parameters",
            failure_code="invalid_schema",
            field="args_schema",
            safe_message="args_schema.properties must describe the exported function parameters.",
        )

    if set(properties) != set(parameter_names):
        raise SandboxToolInputMismatchError("parameter_names_mismatch", list(properties), list(parameter_names))

    required = args_schema.get("required", [])
    if not isinstance(required, list) or any(not isinstance(name, str) for name in required):
        raise SandboxToolRegistrationError(
            "args_schema required must be a list of parameter names",
            failure_code="invalid_schema",
            field="args_schema",
            safe_message="args_schema.required must be a list of parameter names.",
        )
    inferred_required = inferred_schema.get("required", [])
    if set(required) != set(inferred_required):
        raise SandboxToolInputMismatchError("required_inputs_mismatch", required, inferred_required)


__all__ = [
    "SandboxToolRegistrationError",
    "SandboxToolInputMismatchError",
    "ResolvedSandboxToolRegistration",
    "resolve_sandbox_tool_registration",
]
