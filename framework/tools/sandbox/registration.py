"""Normalize Path A (SDK/API) Deno tool registration requests."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from framework.tools.jsdoc_tool_parser import (
    JSDocToolParserError,
    ParsedSandboxTool,
    infer_single_export_from_source,
)


class DenoToolRegistrationError(ValueError):
    """Raised when a Deno tool registration request is invalid."""


@dataclass(frozen=True)
class ResolvedDenoToolRegistration:
    sandbox_mode: str
    export_name: str
    param_names: list[str]
    args_schema: dict[str, Any]
    param_descriptions: dict[str, str]
    integration_dependencies: list[dict[str, str]]
    network_allowlist: list[str]
    supports_async: bool


def resolve_deno_tool_registration(
    *,
    name: str,
    description: str,
    function_code: str,
    sandbox_mode: str = "deno",
    export_name: str | None = None,
    param_names: list[str] | None = None,
    args_schema: dict[str, Any] | None = None,
    param_descriptions: dict[str, str] | None = None,
    integration_dependencies: list[dict[str, str]] | None = None,
    network_allowlist: list[str] | None = None,
    supports_async: bool = False,
) -> ResolvedDenoToolRegistration:
    """Merge explicit API fields with JSDoc/signature inference for inline Deno tools."""
    if sandbox_mode != "deno":
        raise DenoToolRegistrationError(f"Unsupported sandbox_mode {sandbox_mode!r}; use 'deno'")

    inferred = _parse_inline_deno_tool(function_code, tool_name=name, description=description)

    resolved_export = export_name or inferred.export_name
    if export_name and export_name != inferred.export_name:
        raise DenoToolRegistrationError(
            f"export_name {export_name!r} does not match exported function {inferred.export_name!r}"
        )
    if name != inferred.name and name != inferred.export_name:
        raise DenoToolRegistrationError(f"tool name {name!r} does not match exported function {inferred.export_name!r}")

    resolved_param_names = list(param_names or inferred.param_names())
    inferred_schema = inferred.args_schema()
    if args_schema is not None and args_schema != inferred_schema:
        raise DenoToolRegistrationError("args_schema conflicts with the JavaScript function signature")
    resolved_schema = inferred_schema

    api_param_descriptions = dict(param_descriptions or {})
    inferred_param_descriptions = inferred.param_descriptions()
    merged_param_descriptions = {**inferred_param_descriptions, **api_param_descriptions}

    api_integration_deps = list(integration_dependencies or [])
    inferred_integration_deps = inferred.integration_dependencies_payload()
    if api_integration_deps and inferred_integration_deps and api_integration_deps != inferred_integration_deps:
        raise DenoToolRegistrationError("integration_dependencies conflicts with JSDoc-derived dependencies")
    resolved_integration_deps = api_integration_deps or inferred_integration_deps

    api_network = list(network_allowlist or [])
    inferred_network = list(inferred.network_allowlist)
    if api_network and inferred_network and api_network != inferred_network:
        raise DenoToolRegistrationError("network_allowlist conflicts with JSDoc-derived @allowNet hosts")
    resolved_network = api_network or inferred_network

    resolved_supports_async = supports_async or inferred.is_async

    return ResolvedDenoToolRegistration(
        sandbox_mode="deno",
        export_name=resolved_export,
        param_names=resolved_param_names,
        args_schema=resolved_schema,
        param_descriptions=merged_param_descriptions,
        integration_dependencies=resolved_integration_deps,
        network_allowlist=resolved_network,
        supports_async=resolved_supports_async,
    )


def _parse_inline_deno_tool(source: str, *, tool_name: str, description: str) -> ParsedSandboxTool:
    try:
        return infer_single_export_from_source(source, tool_name=tool_name, fallback_description=description)
    except JSDocToolParserError as exc:
        raise DenoToolRegistrationError(f"function_code must be valid JavaScript/TypeScript: {exc}") from exc


__all__ = [
    "DenoToolRegistrationError",
    "ResolvedDenoToolRegistration",
    "resolve_deno_tool_registration",
]
