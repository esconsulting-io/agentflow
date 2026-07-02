"""Normalize Path A (SDK/API) Deno tool registration requests."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any

from framework.integrations.tool_dependencies import IntegrationDependencyMode
from framework.tools.jsdoc_tool_parser import (
    JSDocToolParserError,
    ParsedSandboxTool,
    infer_single_export_from_source,
)

_JS_EXPORT_RE = re.compile(r"export\s+(?:async\s+)?function\s+", re.MULTILINE)
_ASYNC_JS_EXPORT_RE = re.compile(r"export\s+async\s+function\s+", re.MULTILINE)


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


def looks_like_javascript_source(function_code: str) -> bool:
    stripped = function_code.strip()
    if not stripped:
        return False
    if _JS_EXPORT_RE.search(stripped):
        return True
    return "def " not in stripped and ("=>" in stripped or "const " in stripped)


def looks_like_python_source(function_code: str) -> bool:
    stripped = function_code.strip()
    if not stripped:
        return False
    if "def " in stripped or stripped.startswith("async def "):
        return True
    return not looks_like_javascript_source(stripped)


def resolve_deno_tool_registration(
    *,
    name: str,
    description: str,
    function_code: str,
    sandbox_mode: str = "auto",
    export_name: str | None = None,
    param_names: list[str] | None = None,
    args_schema: dict[str, Any] | None = None,
    param_descriptions: dict[str, str] | None = None,
    integration_dependencies: list[dict[str, str]] | None = None,
    network_allowlist: list[str] | None = None,
    supports_async: bool = False,
) -> ResolvedDenoToolRegistration:
    """Merge explicit API fields with JSDoc/signature inference for inline Deno tools."""
    if sandbox_mode == "restricted":
        raise DenoToolRegistrationError("sandbox_mode='restricted' is not valid for JavaScript tools; use 'deno'")
    if sandbox_mode not in {"auto", "deno"}:
        raise DenoToolRegistrationError(f"Unsupported sandbox_mode {sandbox_mode!r} for JavaScript tools")

    if not looks_like_javascript_source(function_code):
        raise DenoToolRegistrationError("function_code does not look like a JavaScript/TypeScript export")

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
    resolved_schema = args_schema if args_schema is not None else inferred_schema
    if args_schema is not None and _schemas_conflict(args_schema, inferred_schema):
        raise DenoToolRegistrationError("args_schema conflicts with JSDoc-derived schema")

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

    resolved_supports_async = supports_async or bool(_ASYNC_JS_EXPORT_RE.search(function_code))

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


def validate_python_tool_sandbox_mode(sandbox_mode: str) -> None:
    if sandbox_mode == "deno":
        raise DenoToolRegistrationError(
            "sandbox_mode='deno' requires JavaScript/TypeScript function_code; use export function syntax"
        )


def _parse_inline_deno_tool(source: str, *, tool_name: str, description: str) -> ParsedSandboxTool:
    try:
        return infer_single_export_from_source(source, tool_name=tool_name, fallback_description=description)
    except JSDocToolParserError as exc:
        raise DenoToolRegistrationError(str(exc)) from exc


def _schemas_conflict(explicit: dict[str, Any], inferred: dict[str, Any]) -> bool:
    return _normalize_schema(explicit) != _normalize_schema(inferred)


def _normalize_schema(schema: dict[str, Any]) -> str:
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        properties = {}
    normalized_properties = {
        key: {k: v for k, v in value.items() if k in {"type", "description", "items", "additionalProperties"}}
        if isinstance(value, dict)
        else value
        for key, value in sorted(properties.items())
    }
    required = schema.get("required")
    if not isinstance(required, list):
        required = []
    payload = {
        "type": schema.get("type", "object"),
        "properties": normalized_properties,
        "required": sorted(required),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def validate_integration_dependencies_payload(deps: list[dict[str, str]]) -> list[dict[str, str]]:
    normalized: list[dict[str, str]] = []
    for entry in deps:
        integration_id = entry.get("integration_id")
        mode_raw = entry.get("mode")
        if not integration_id or not mode_raw:
            raise DenoToolRegistrationError("integration_dependencies entries require integration_id and mode")
        try:
            mode = IntegrationDependencyMode(str(mode_raw))
        except ValueError as exc:
            raise DenoToolRegistrationError(f"Invalid integration dependency mode {mode_raw!r}") from exc
        normalized.append({"integration_id": str(integration_id), "mode": mode.value})
    return normalized


__all__ = [
    "DenoToolRegistrationError",
    "ResolvedDenoToolRegistration",
    "looks_like_javascript_source",
    "looks_like_python_source",
    "resolve_deno_tool_registration",
    "validate_integration_dependencies_payload",
    "validate_python_tool_sandbox_mode",
]
