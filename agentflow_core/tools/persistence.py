"""Validate stored tool definitions and translate between tool rows and catalog records."""

from typing import Any

from agentflow_core.catalog.mcp_tools import _approval_timeout_from_config, validate_mcp_tool_configuration
from agentflow_core.integrations.custom_api_models import parse_custom_api_tool_configuration
from agentflow_core.tool_catalog import (
    BOUND_ARGUMENTS_KEY,
    CUSTOM_TOOL_SOURCE,
    LOCKED_ARGUMENTS_KEY,
    MCP_SERVER_TOOL_SOURCE,
    TOOLKIT_TOOL_SOURCE,
    ToolSource,
    validate_tool_source,
)
from agentflow_core.tools.tool import Tool

_CUSTOM_API_TOOL_CONFIGURATION_KEYS: frozenset[str] = frozenset(
    {
        "approval_timeout",
        "auth",
        BOUND_ARGUMENTS_KEY,
        "custom_api",
        "execution_timeout",
        LOCKED_ARGUMENTS_KEY,
        "require_approval",
        "supports_async",
    }
)


class UnsupportedPythonToolError(ValueError):
    """Raised when a tool row holds Python ``function_code``, which no runtime executes.

    Migration ``0337_archive_python_function_code_tools`` archives every saved Python row, so loading one is a bug.
    """

    def __init__(self, tool_name: str) -> None:
        self.tool_name = tool_name
        super().__init__(
            f"Tool {tool_name!r} is a saved Python function-code tool. Python function-code tools are no longer "
            "supported; recreate it as a JavaScript tool with sandbox_mode='sugarbun'."
        )


def _is_python_function_code_row(function_code: Any, configuration: dict[str, Any]) -> bool:
    return (
        isinstance(function_code, str)
        and bool(function_code.strip())
        and configuration.get("sandbox_mode") != "sugarbun"
    )


def _validate_tool_runtime_contract(
    *,
    name: str,
    description: str | None,
    function_code: Any,
    configuration: dict[str, Any],
    source: ToolSource = CUSTOM_TOOL_SOURCE,
) -> None:

    source = validate_tool_source(source)
    if source == CUSTOM_TOOL_SOURCE and "custom_api" in configuration:
        if function_code is not None:
            raise ValueError("Custom API tools must persist function_code=NULL")
        extras = sorted(set(configuration) - _CUSTOM_API_TOOL_CONFIGURATION_KEYS)
        if extras:
            raise ValueError(f"Unsupported custom API tool configuration keys: {extras}")
        if configuration.get("auth") != "service":
            raise ValueError("Custom API tools require auth='service'")
        if configuration.get("supports_async") is not False:
            raise ValueError("Custom API tools do not support asynchronous dispatch")
        execution_timeout = configuration.get("execution_timeout")
        if (
            isinstance(execution_timeout, bool)
            or not isinstance(execution_timeout, int | float)
            or execution_timeout <= 0
        ):
            raise ValueError("Custom API tool execution_timeout must be a positive number")
        _approval_timeout_from_config(configuration)
        parse_custom_api_tool_configuration(configuration)
        return
    if source == MCP_SERVER_TOOL_SOURCE:
        validate_mcp_tool_configuration(function_code, configuration)
        return
    if source == TOOLKIT_TOOL_SOURCE and (function_code or "") == "":
        if not configuration.get("export_name"):
            raise ValueError("customer_toolkit tools require configuration.export_name")
        if configuration.get("sandbox_mode") != "sugarbun":
            raise ValueError("customer_toolkit tools require sandbox_mode='sugarbun'")
        return
    if _is_python_function_code_row(function_code, configuration):
        raise UnsupportedPythonToolError(name)
    if configuration.get("sandbox_mode") == "sugarbun" and (function_code or "").strip():
        if not configuration.get("export_name"):
            raise ValueError("JavaScript tools require configuration.export_name")
        execution_timeout = configuration.get("execution_timeout")
        schema = configuration.get("args_schema") or {"type": "object", "properties": {}}
        Tool(
            name=name,
            description=description or "",
            function_code=function_code,
            args_schema=schema,
            param_descriptions=configuration.get("param_descriptions"),
            secure_execution=configuration.get("secure_execution", True),
            sandbox_mode="sugarbun",
            execution_timeout=10.0 if execution_timeout is None else execution_timeout,
            auth=configuration.get("auth"),
            supports_async=configuration.get("supports_async", False),
        )
        return
    if function_code is None:
        raise ValueError("Only remote-backed tools may persist function_code=NULL")
    raise ValueError("Tools with function_code require JavaScript source and sandbox_mode='sugarbun'")
