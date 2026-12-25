"""Discover exported sandbox tools with ``sugarbun inspect`` and prove they bundle."""

from __future__ import annotations

import re
from typing import Any

from agentflow_core.tools.sandbox.discovery_errors import SandboxDiscoverError, SandboxValidationUnavailable
from agentflow_core.tools.sandbox.sugarbun_sdk import (
    AGENTFLOW_SANDBOX_MODULE,
    SugarbunUnavailable,
    agentflow_sandbox_virtual_modules,
    import_sugarbun,
    sugarbun_source_name,
)

_UNAVAILABLE_MESSAGE = "Tool validation is unavailable. Please retry when SugarBun is available."
# SugarBun's wording for the one diagnostic whose AgentFlow message differs.
_SUGARBUN_INVALID_PARAMETER_RE = re.compile(r"^Function '(.+)' has invalid parameter name '(.*)'$", re.DOTALL)
_BUNDLE_ERROR_RE = re.compile(r"^\S+\s+error\s+\[[A-Z_]+\]\s+(.+)$", re.MULTILINE)
_VIRTUAL_MODULE_PREFIX = "\\0sugarbun-module:"


def discover_exported_tools_with_sugarbun(source: str, *, filename: str = "module.ts") -> list[dict[str, Any]]:
    """Return SugarBun's code facts for every exported tool: names, schema, ``param_names`` and raw JSDoc tags."""
    if not source.strip():
        raise SandboxDiscoverError("source cannot be blank")
    try:
        name = sugarbun_source_name(filename)
    except ValueError as exc:
        raise SandboxDiscoverError(str(exc)) from exc
    try:
        sugarbun = import_sugarbun()
    except SugarbunUnavailable as exc:
        raise SandboxValidationUnavailable(_UNAVAILABLE_MESSAGE) from exc

    try:
        inspection = sugarbun.inspect_source(source, name=name, modules=[AGENTFLOW_SANDBOX_MODULE])
    except (sugarbun.SugarbunError, OSError) as exc:
        raise SandboxValidationUnavailable(_UNAVAILABLE_MESSAGE) from exc
    errors = [diagnostic for diagnostic in inspection.diagnostics if diagnostic.severity == "error"]
    if errors:
        message = errors[0].message
        # SugarBun's inspector refuses bare-package, URL and node: imports; AgentFlow reports them as import policy.
        failure_code = "import_policy" if "disallowed external import" in message else "invalid_source"
        raise SandboxDiscoverError(_agentflow_diagnostic_message(message), failure_code=failure_code)
    if not inspection.tools:
        raise SandboxDiscoverError("No exported functions found in source")

    try:
        sugarbun.bundle_source(source, name=name, toolkit=True, modules=agentflow_sandbox_virtual_modules())
    except sugarbun.PrepareError as exc:
        raise SandboxDiscoverError(_bundle_error_message(exc.stderr), failure_code="import_policy") from exc
    except (sugarbun.SugarbunError, OSError) as exc:
        raise SandboxValidationUnavailable(_UNAVAILABLE_MESSAGE) from exc
    return list(inspection.tools)


def _agentflow_diagnostic_message(message: str) -> str:
    invalid_parameter = _SUGARBUN_INVALID_PARAMETER_RE.fullmatch(message)
    if invalid_parameter:
        function_name, parameter = invalid_parameter.groups()
        return f"Tool {function_name!r} has an invalid parameter name {parameter!r}"
    return message


def _bundle_error_message(stderr: str) -> str:
    match = _BUNDLE_ERROR_RE.search(stderr)
    detail = match.group(1).strip() if match else "the module could not be bundled"
    return f"Toolkit bundle failed: {detail.replace(_VIRTUAL_MODULE_PREFIX, '')}"


__all__ = ["discover_exported_tools_with_sugarbun"]
