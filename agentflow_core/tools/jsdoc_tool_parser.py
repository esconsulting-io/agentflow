"""Discover JavaScript sandbox tool contracts from JavaScript/TypeScript source.

``sugarbun inspect`` reports code facts (export names, parameters, the input schema,
and raw JSDoc tags). AgentFlow owns the meaning of every tag; that interpretation
lives in ``interpret_sandbox_jsdoc_tags``.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, replace
import json
import re
from typing import Any

from agentflow_core.integrations.tool_dependencies import IntegrationDependencyMode
from agentflow_core.tools.sandbox.discovery_errors import SandboxDiscoverError, SandboxValidationUnavailable
from agentflow_core.tools.sandbox.network_allowlist import validate_sandbox_network_allowlist
from agentflow_core.tools.sandbox.sugarbun_discover import discover_exported_tools_with_sugarbun

_CUSTOMER_TOOL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_MODULE_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")
_UNSUPPORTED_INTEGRATION_DEPENDENCY_TAGS = frozenset(
    {"integrationDependencies.integration_id", "integrationDependencies.mode"}
)


class JSDocToolParserError(ValueError):
    """Raised when source cannot be parsed into valid tool specs."""

    def __init__(self, message: str, *, failure_code: str = "invalid_source"):
        super().__init__(message)
        self.failure_code = failure_code


@dataclass(frozen=True)
class JSDocTag:
    """One JSDoc tag exactly as written: ``@name text``."""

    name: str
    text: str


@dataclass(frozen=True)
class ParsedToolParam:
    name: str
    description: str
    required: bool


@dataclass(frozen=True)
class ParsedIntegrationDependency:
    integration_id: str
    mode: IntegrationDependencyMode


@dataclass(frozen=True)
class ParsedSandboxTool:
    export_name: str
    name: str
    description: str
    input_schema: dict[str, Any]
    params: tuple[ParsedToolParam, ...] = ()
    integration_dependencies: tuple[ParsedIntegrationDependency, ...] = ()
    network_allowlist: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    group: str | None = None
    icon: str | None = None
    timeline_source: str | None = None
    require_approval: bool = False

    def args_schema(self) -> dict[str, Any]:
        return copy.deepcopy(self.input_schema)

    def param_descriptions(self) -> dict[str, str]:
        return {param.name: param.description for param in self.params if param.description}

    def param_names(self) -> tuple[str, ...]:
        return tuple(param.name for param in self.params)

    def integration_dependencies_payload(self) -> list[dict[str, str]]:
        return [{"integration_id": dep.integration_id, "mode": dep.mode.value} for dep in self.integration_dependencies]


@dataclass(frozen=True)
class SandboxToolTagMetadata:
    integration_dependencies: tuple[ParsedIntegrationDependency, ...] = ()
    network_allowlist: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    group: str | None = None
    icon: str | None = None
    timeline_source: str | None = None
    require_approval: bool = False


def validate_module_name(module_name: str) -> str:
    if not _MODULE_NAME_RE.fullmatch(module_name):
        raise JSDocToolParserError(
            "module_name must be lowercase alphanumeric, underscore, or hyphen, and start with a letter"
        )
    return module_name


def parse_sandbox_tools_from_source(
    source: str, *, filename: str = "module.ts", single_export: bool = False
) -> list[ParsedSandboxTool]:
    """Parse every exported function in a JS/TS module into tool contracts."""
    try:
        tools = [
            parsed_tool_from_preview(entry)
            for entry in discover_exported_tools_with_sugarbun(source, filename=filename)
        ]
    except SandboxValidationUnavailable:
        raise
    except JSDocToolParserError:
        raise
    except SandboxDiscoverError as exc:
        raise JSDocToolParserError(str(exc), failure_code=exc.failure_code) from exc

    if single_export and len(tools) != 1:
        raise JSDocToolParserError("An inline tool must export exactly one named JavaScript function")
    seen_names: set[str] = set()
    for tool in tools:
        if tool.name in seen_names:
            raise JSDocToolParserError(f"Duplicate tool name {tool.name!r} in module")
        seen_names.add(tool.name)
    return tools


def infer_single_export_from_source(
    source: str,
    *,
    tool_name: str,
    fallback_description: str,
    single_export: bool = False,
) -> ParsedSandboxTool:
    """Infer a single exported function contract for Path A inline tools."""
    tools = parse_sandbox_tools_from_source(source, single_export=single_export)
    by_name = [tool for tool in tools if tool.name == tool_name or tool.export_name == tool_name]
    if len(by_name) == 1:
        tool = by_name[0]
        if tool.description == _default_description(tool.export_name) and fallback_description.strip():
            return replace(tool, description=fallback_description.strip())
        return tool
    if len(tools) == 1:
        only = tools[0]
        if only.export_name != tool_name and only.name != tool_name:
            raise JSDocToolParserError(f"exported function {only.export_name!r} does not match tool name {tool_name!r}")
        if only.description == _default_description(only.export_name) and fallback_description.strip():
            return replace(only, description=fallback_description.strip())
        return only
    raise JSDocToolParserError(
        "function_code exports multiple functions; use toolkit import or ensure one export matches tool name"
    )


def interpret_sandbox_jsdoc_tags(tags: list[JSDocTag], tool_name: str) -> SandboxToolTagMetadata:
    """Interpret raw JSDoc tags into AgentFlow tool metadata.

    ``@name``, ``@description`` and ``@param`` are code facts that ``sugarbun inspect`` already applied to the
    preview's name, description and schema, so they are ignored here.
    """
    integration_dependencies: list[ParsedIntegrationDependency] = []
    allow_net_tags: list[str] = []
    parsed_tags: list[str] = []
    group: str | None = None
    icon: str | None = None
    timeline_source: str | None = None
    require_approval = False

    for tag in tags:
        tag_name = tag.name
        tag_value = tag.text.strip()
        if tag_name == "tags":
            parsed_tags.extend(part.strip() for part in tag_value.split(",") if part.strip())
        elif tag_name in ("group", "category"):
            if tag_value:
                group = tag_value
        elif tag_name == "icon":
            if tag_value:
                icon = tag_value
        elif tag_name == "timelineSource":
            if tag_value:
                timeline_source = tag_value
        elif tag_name in ("sourceType", "source_type"):
            raise JSDocToolParserError(
                f"Tool {tool_name!r} uses removed JSDoc tag @{tag_name}; rename it to @timelineSource"
            )
        elif tag_name == "requireApproval":
            require_approval = _parse_require_approval(tag_value, tool_name)
        elif tag_name == "allowNet":
            allow_net_tags.append(tag_value)
        elif tag_name.startswith("integration.") or tag_name in _UNSUPPORTED_INTEGRATION_DEPENDENCY_TAGS:
            raise JSDocToolParserError(
                f"Tool {tool_name!r} uses unsupported JSDoc tag @{tag_name}; "
                "declare dependencies as @integrationDependencies.<integration_id> <mode>"
            )
        elif tag_name.startswith("integrationDependencies."):
            integration_id = tag_name.split(".", 1)[1]
            if not tag_value:
                raise JSDocToolParserError(
                    f"Tool {tool_name!r} integration dependency {integration_id!r} is missing mode"
                )
            integration_dependencies.append(_parse_integration_dependency(integration_id, tag_value, tool_name))

    if len(allow_net_tags) > 1:
        raise JSDocToolParserError(
            f"Tool {tool_name!r} declares @allowNet more than once; list every host in one @allowNet tag"
        )

    return SandboxToolTagMetadata(
        integration_dependencies=tuple(integration_dependencies),
        network_allowlist=_parse_allow_net_value(allow_net_tags[0], tool_name) if allow_net_tags else (),
        tags=tuple(dict.fromkeys(parsed_tags)),
        group=group,
        icon=icon,
        timeline_source=timeline_source,
        require_approval=require_approval,
    )


def _parse_require_approval(value: str, tool_name: str) -> bool:
    if value in ("", "true"):
        return True
    if value == "false":
        return False
    raise JSDocToolParserError(f"Tool {tool_name!r} @requireApproval must be empty, true, or false")


def _parse_allow_net_value(raw: str, tool_name: str) -> tuple[str, ...]:
    if not raw:
        raise JSDocToolParserError(f"Tool {tool_name!r} @allowNet lists no hosts")
    if not raw.startswith("["):
        raise JSDocToolParserError(
            f'Tool {tool_name!r} @allowNet must be a JSON string array, for example @allowNet ["api.example.com"]'
        )
    try:
        hosts = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise JSDocToolParserError(f"Tool {tool_name!r} has invalid @allowNet JSON") from exc
    if not isinstance(hosts, list) or not all(isinstance(host, str) for host in hosts):
        raise JSDocToolParserError(f"Tool {tool_name!r} @allowNet must be a string array")
    if not hosts:
        raise JSDocToolParserError(f"Tool {tool_name!r} @allowNet lists no hosts")
    try:
        return tuple(
            validate_sandbox_network_allowlist(
                [host.strip() for host in hosts],
                field_name=f"Tool {tool_name!r} @allowNet",
            )
        )
    except ValueError as exc:
        raise JSDocToolParserError(str(exc)) from exc


def _parse_integration_dependency(
    integration_id: str,
    mode_raw: str,
    tool_name: str,
) -> ParsedIntegrationDependency:
    try:
        mode = IntegrationDependencyMode(mode_raw)
    except ValueError as exc:
        raise JSDocToolParserError(
            f"Tool {tool_name!r} has invalid integration mode {mode_raw!r} for {integration_id!r}"
        ) from exc
    return ParsedIntegrationDependency(integration_id=integration_id, mode=mode)


def _default_description(export_name: str) -> str:
    return export_name.replace("_", " ")


def _validated_tool_name(tool_name: str, export_name: str) -> str:
    if not _CUSTOMER_TOOL_NAME_RE.fullmatch(tool_name):
        raise JSDocToolParserError(f"Invalid tool name {tool_name!r} for export {export_name!r}")
    return tool_name


def _tool_from_metadata(
    *,
    export_name: str,
    name: str,
    description: str,
    input_schema: dict[str, Any],
    params: tuple[ParsedToolParam, ...],
    metadata: SandboxToolTagMetadata,
) -> ParsedSandboxTool:
    return ParsedSandboxTool(
        export_name=export_name,
        name=name,
        description=description,
        input_schema=input_schema,
        params=params,
        integration_dependencies=metadata.integration_dependencies,
        network_allowlist=metadata.network_allowlist,
        tags=metadata.tags,
        group=metadata.group,
        icon=metadata.icon,
        timeline_source=metadata.timeline_source,
        require_approval=metadata.require_approval,
    )


def parsed_tool_from_preview(entry: Any) -> ParsedSandboxTool:
    """Turn one ``sugarbun inspect`` tool preview into a tool contract, interpreting its raw JSDoc tags."""
    if not isinstance(entry, dict):
        raise JSDocToolParserError("SugarBun inspect returned an invalid tool preview")
    export_name = entry.get("export_name")
    name = entry.get("name")
    description = entry.get("description")
    schema = entry.get("args_schema")
    param_names = entry.get("param_names")
    raw_tags = entry.get("jsdoc_tags")
    if (
        not isinstance(export_name, str)
        or not isinstance(name, str)
        or not isinstance(description, str)
        or not isinstance(schema, dict)
        or not isinstance(param_names, list)
        or not all(isinstance(param, str) for param in param_names)
        or not isinstance(raw_tags, list)
        or not all(
            isinstance(tag, dict) and isinstance(tag.get("name"), str) and isinstance(tag.get("text"), str)
            for tag in raw_tags
        )
    ):
        raise JSDocToolParserError(f"SugarBun inspect returned an invalid tool preview for {export_name!r}")

    tool_name = _validated_tool_name(name, export_name)
    metadata = interpret_sandbox_jsdoc_tags([JSDocTag(tag["name"], tag["text"]) for tag in raw_tags], tool_name)
    properties = schema.get("properties", {})
    required = set(schema.get("required", []))
    if not isinstance(properties, dict) or set(properties) != set(param_names):
        raise JSDocToolParserError(f"SugarBun inspect returned an invalid tool preview for {export_name!r}")
    params = tuple(
        ParsedToolParam(
            name=param,
            description=str(properties[param].get("description") or ""),
            required=param in required,
        )
        for param in param_names
    )
    return _tool_from_metadata(
        export_name=export_name,
        name=tool_name,
        description=description,
        input_schema=schema,
        params=params,
        metadata=metadata,
    )


__all__ = [
    "JSDocTag",
    "JSDocToolParserError",
    "ParsedIntegrationDependency",
    "ParsedSandboxTool",
    "SandboxToolTagMetadata",
    "infer_single_export_from_source",
    "parsed_tool_from_preview",
    "interpret_sandbox_jsdoc_tags",
    "parse_sandbox_tools_from_source",
    "validate_module_name",
]
