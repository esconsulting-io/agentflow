"""Discover JavaScript sandbox tool contracts from JavaScript/TypeScript source."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Any

from framework.integrations.tool_dependencies import IntegrationDependencyMode
from framework.tools.sandbox.deno_discover import (
    DenoDiscoverError,
    DenoValidationUnavailable,
    discover_exported_tools_from_source,
    parse_unsupported_jsdoc_tag,
)
from framework.tools.sandbox.import_policy import validate_sandbox_module_imports
from framework.tools.sandbox.network_allowlist import validate_sandbox_network_allowlist

_CUSTOMER_TOOL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_MODULE_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")
_ALLOW_NET_JSON_RE = re.compile(r"@allowNet\s+\{string\[\]\}\s*(\[[\s\S]*?\])", re.MULTILINE)


class JSDocToolParserError(ValueError):
    """Raised when source cannot be parsed into valid tool specs."""


@dataclass(frozen=True)
class ParsedToolParam:
    name: str
    description: str
    ts_type: dict[str, Any] | None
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
    params: tuple[ParsedToolParam, ...] = ()
    integration_dependencies: tuple[ParsedIntegrationDependency, ...] = ()
    network_allowlist: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    group: str | None = None
    icon: str | None = None
    timeline_source: str | None = None
    require_approval: bool = False
    is_async: bool = False

    def args_schema(self) -> dict[str, Any]:
        properties: dict[str, Any] = {}
        required: list[str] = []
        for param in self.params:
            schema = _deno_param_type_to_schema(param.ts_type)
            if param.description:
                schema = {**schema, "description": param.description}
            properties[param.name] = schema
            if param.required:
                required.append(param.name)
        payload: dict[str, Any] = {"type": "object", "properties": properties}
        if required:
            payload["required"] = required
        return payload

    def param_descriptions(self) -> dict[str, str]:
        return {param.name: param.description for param in self.params if param.description}

    def param_names(self) -> tuple[str, ...]:
        return tuple(param.name for param in self.params)

    def integration_dependencies_payload(self) -> list[dict[str, str]]:
        return [{"integration_id": dep.integration_id, "mode": dep.mode.value} for dep in self.integration_dependencies]


@dataclass
class ParsedToolModule:
    module_name: str
    tools: list[ParsedSandboxTool] = field(default_factory=list)
    sha256: str | None = None


def validate_module_name(module_name: str) -> str:
    if not _MODULE_NAME_RE.fullmatch(module_name):
        raise JSDocToolParserError(
            "module_name must be lowercase alphanumeric, underscore, or hyphen, and start with a letter"
        )
    return module_name


def parse_sandbox_tools_from_source(source: str, *, filename: str = "module.ts") -> list[ParsedSandboxTool]:
    """Parse every exported function in a JS/TS module into tool contracts."""
    try:
        validate_sandbox_module_imports(source, field_name="source")
    except ValueError as exc:
        raise JSDocToolParserError(str(exc)) from exc
    try:
        discovered = discover_exported_tools_from_source(source, filename=filename)
    except DenoValidationUnavailable:
        raise
    except DenoDiscoverError as exc:
        raise JSDocToolParserError(str(exc)) from exc
    tools: list[ParsedSandboxTool] = []
    seen_exports: set[str] = set()
    seen_names: set[str] = set()

    for entry in discovered:
        tool = _parsed_tool_from_discovered(entry)
        if tool.export_name in seen_exports:
            raise JSDocToolParserError(f"Duplicate export {tool.export_name!r} in module")
        if tool.name in seen_names:
            raise JSDocToolParserError(f"Duplicate tool name {tool.name!r} in module")
        seen_exports.add(tool.export_name)
        seen_names.add(tool.name)
        tools.append(tool)

    return tools


def infer_single_export_from_source(
    source: str,
    *,
    tool_name: str,
    fallback_description: str,
) -> ParsedSandboxTool:
    """Infer a single exported function contract for Path A inline tools."""
    tools = parse_sandbox_tools_from_source(source)
    by_name = [tool for tool in tools if tool.name == tool_name or tool.export_name == tool_name]
    if len(by_name) == 1:
        tool = by_name[0]
        if tool.description == _default_description(tool.export_name) and fallback_description.strip():
            return _with_description(tool, fallback_description.strip())
        return tool
    if len(tools) == 1:
        only = tools[0]
        if only.export_name != tool_name and only.name != tool_name:
            raise JSDocToolParserError(f"exported function {only.export_name!r} does not match tool name {tool_name!r}")
        if only.description == _default_description(only.export_name) and fallback_description.strip():
            return _with_description(only, fallback_description.strip())
        return only
    raise JSDocToolParserError(
        "function_code exports multiple functions; use toolkit import or ensure one export matches tool name"
    )


def _parsed_tool_from_discovered(entry: dict[str, Any]) -> ParsedSandboxTool:
    export_name = str(entry["export_name"])
    jsdoc = entry.get("jsdoc") if isinstance(entry.get("jsdoc"), dict) else {}
    metadata = _parse_jsdoc_metadata(jsdoc, export_name)
    tool_name = metadata["name"] or export_name
    if not _CUSTOMER_TOOL_NAME_RE.fullmatch(tool_name):
        raise JSDocToolParserError(f"Invalid tool name {tool_name!r} for export {export_name!r}")

    description = metadata["description"] or _default_description(export_name)
    params = _parse_params_from_discovered(entry.get("params"), jsdoc, tool_name)

    return ParsedSandboxTool(
        export_name=export_name,
        name=tool_name,
        description=description,
        params=params,
        integration_dependencies=metadata["integration_dependencies"],
        network_allowlist=metadata["network_allowlist"],
        tags=metadata["tags"],
        group=metadata["group"],
        icon=metadata["icon"],
        timeline_source=metadata["timeline_source"],
        require_approval=metadata["require_approval"],
        is_async=bool(entry.get("is_async")),
    )


def _with_description(tool: ParsedSandboxTool, description: str) -> ParsedSandboxTool:
    return ParsedSandboxTool(
        export_name=tool.export_name,
        name=tool.name,
        description=description,
        params=tool.params,
        integration_dependencies=tool.integration_dependencies,
        network_allowlist=tool.network_allowlist,
        tags=tool.tags,
        group=tool.group,
        icon=tool.icon,
        timeline_source=tool.timeline_source,
        require_approval=tool.require_approval,
        is_async=tool.is_async,
    )


def _default_description(export_name: str) -> str:
    return export_name.replace("_", " ")


def _parse_jsdoc_metadata(jsdoc: dict[str, Any], tool_name: str) -> dict[str, Any]:
    description = str(jsdoc.get("doc") or "").strip()
    tags = jsdoc.get("tags")
    if not isinstance(tags, list):
        tags = []

    param_descriptions: dict[str, str] = {}
    integration_dependencies: list[ParsedIntegrationDependency] = []
    network_allowlist: list[str] = []
    parsed_tags: list[str] = []
    group: str | None = None
    icon: str | None = None
    timeline_source: str | None = None
    require_approval = False
    custom_name: str | None = None

    for tag in tags:
        if not isinstance(tag, dict):
            continue
        kind = str(tag.get("kind") or "")
        if kind == "param":
            name = tag.get("name")
            doc = tag.get("doc")
            if isinstance(name, str) and isinstance(doc, str) and doc.strip():
                param_descriptions[name] = doc.strip()
            continue
        if kind == "tags":
            raw_tags = tag.get("tags")
            if isinstance(raw_tags, list):
                for entry in raw_tags:
                    if isinstance(entry, str) and entry.strip():
                        parsed_tags.extend(part for part in entry.split() if part)
            continue
        if kind == "category":
            doc = tag.get("doc")
            if isinstance(doc, str) and doc.strip():
                group = doc.strip()
            continue
        if kind != "unsupported":
            continue
        value = tag.get("value")
        if not isinstance(value, str) or not value.strip():
            continue
        tag_name, tag_value = parse_unsupported_jsdoc_tag(value)
        if tag_name == "name" and tag_value:
            custom_name = tag_value
        elif tag_name == "description" and tag_value:
            description = tag_value
        elif tag_name == "group" and tag_value:
            group = tag_value
        elif tag_name == "icon" and tag_value:
            icon = tag_value
        elif tag_name == "timelineSource" and tag_value:
            timeline_source = tag_value
        elif tag_name in ("sourceType", "source_type"):
            raise JSDocToolParserError(
                f"Tool {tool_name!r} uses removed JSDoc tag @{tag_name}; rename it to @timelineSource"
            )
        elif tag_name == "requireApproval":
            require_approval = (tag_value or "false").lower() == "true"
        elif tag_name == "allowNet":
            network_allowlist.extend(_parse_allow_net_value(tag_value or "", tool_name))
        elif tag_name.startswith("integrationDependencies."):
            integration_id = tag_name.split(".", 1)[1]
            if integration_id in {"integration_id", "mode"}:
                continue
            if not tag_value:
                raise JSDocToolParserError(
                    f"Tool {tool_name!r} integration dependency {integration_id!r} is missing mode"
                )
            integration_dependencies.append(_parse_integration_dependency(integration_id, tag_value, tool_name))
        elif tag_name == "integrationDependencies.integration_id" or tag_name == "integrationDependencies.mode":
            continue

    if not integration_dependencies:
        integration_id = _unsupported_tag_value(
            tags, "integrationDependencies.integration_id"
        ) or _unsupported_tag_value(tags, "integration.integration_id")
        mode_raw = _unsupported_tag_value(tags, "integrationDependencies.mode") or _unsupported_tag_value(
            tags, "integration.mode"
        )
        if integration_id:
            if not mode_raw:
                raise JSDocToolParserError(f"Tool {tool_name!r} declares integration_id without mode")
            integration_dependencies.append(_parse_integration_dependency(integration_id, mode_raw, tool_name))

    return {
        "name": custom_name,
        "description": description,
        "integration_dependencies": tuple(integration_dependencies),
        "network_allowlist": _normalize_network_allowlist(network_allowlist, tool_name),
        "tags": tuple(dict.fromkeys(parsed_tags)),
        "group": group,
        "icon": icon,
        "timeline_source": timeline_source,
        "require_approval": require_approval,
        "param_descriptions": param_descriptions,
    }


def _unsupported_tag_value(tags: list[dict[str, Any]], full_tag: str) -> str | None:
    for tag in tags:
        if not isinstance(tag, dict) or tag.get("kind") != "unsupported":
            continue
        value = tag.get("value")
        if not isinstance(value, str):
            continue
        tag_name, tag_value = parse_unsupported_jsdoc_tag(value)
        if tag_name == full_tag and tag_value:
            return tag_value
    return None


def _parse_params_from_discovered(
    raw_params: Any,
    jsdoc: dict[str, Any],
    tool_name: str,
) -> tuple[ParsedToolParam, ...]:
    metadata = _parse_jsdoc_metadata(jsdoc, tool_name)
    param_descriptions = metadata["param_descriptions"]
    if not isinstance(raw_params, list):
        return ()

    params: list[ParsedToolParam] = []
    for raw in raw_params:
        if not isinstance(raw, dict):
            continue
        # Deno represents defaulted parameters as assignments with the named
        # parameter nested on the left, rather than as top-level identifiers.
        defaulted = raw.get("kind") == "assign"
        if defaulted:
            raw = raw.get("left")
            if not isinstance(raw, dict):
                continue
        name = raw.get("name")
        if not isinstance(name, str) or not name:
            continue
        if not _CUSTOMER_TOOL_NAME_RE.fullmatch(name):
            raise JSDocToolParserError(f"Tool {tool_name!r} has an invalid parameter name {name!r}")
        ts_type = raw.get("tsType")
        params.append(
            ParsedToolParam(
                name=name,
                description=param_descriptions.get(name, ""),
                ts_type=ts_type if isinstance(ts_type, dict) else None,
                required=not defaulted and not bool(raw.get("optional")),
            )
        )
    return tuple(params)


def _deno_param_type_to_schema(ts_type: Any) -> dict[str, Any]:
    if not isinstance(ts_type, dict):
        return {"type": "string"}
    kind = ts_type.get("kind")
    value = ts_type.get("value")
    if kind == "array":
        return {"type": "array", "items": _deno_param_type_to_schema(value)}
    if kind == "typeLiteral" and isinstance(value, dict):
        properties: dict[str, Any] = {}
        required: list[str] = []
        for prop in value.get("properties", []):
            name = prop.get("name")
            if not isinstance(name, str):
                continue
            properties[name] = _deno_param_type_to_schema(prop.get("tsType"))
            if not prop.get("optional"):
                required.append(name)
        schema: dict[str, Any] = {"type": "object", "properties": properties}
        if required:
            schema["required"] = required
        return schema
    if kind == "typeRef" and isinstance(value, dict) and value.get("typeName") == "Record":
        params = value.get("typeParams")
        if isinstance(params, list) and len(params) == 2 and _deno_param_type_repr(params[0]) == "string":
            return {"type": "object", "additionalProperties": _deno_param_type_to_schema(params[1])}
    return _ts_type_repr_to_schema(_deno_param_type_repr(ts_type))


def _deno_param_type_repr(ts_type: Any) -> str:
    if not isinstance(ts_type, dict):
        return "string"
    repr_value = ts_type.get("repr")
    if isinstance(repr_value, str) and repr_value.strip():
        return repr_value.strip()
    kind = ts_type.get("kind")
    if kind == "keyword" and isinstance(ts_type.get("value"), str):
        return ts_type["value"]
    if kind == "array":
        inner = _deno_param_type_repr(ts_type.get("value"))
        return f"{inner}[]"
    return "string"


def _ts_type_repr_to_schema(ts_type: str) -> dict[str, Any]:
    cleaned = ts_type.strip()
    if cleaned.endswith("[]"):
        inner = _ts_type_repr_to_schema(cleaned[:-2])
        return {"type": "array", "items": inner or {"type": "string"}}
    mapping = {
        "string": {"type": "string"},
        "number": {"type": "number"},
        "boolean": {"type": "boolean"},
        "integer": {"type": "integer"},
        "any": {},
        "unknown": {},
        "void": {},
    }
    if cleaned in mapping:
        return dict(mapping[cleaned])
    record_match = re.fullmatch(r"Record<string,\s*(.+?)>", cleaned)
    if record_match:
        inner = record_match.group(1).strip()
        return {"type": "object", "additionalProperties": _ts_type_repr_to_schema(inner)}
    return {"type": "string"}


def _parse_allow_net_value(raw: str, tool_name: str) -> list[str]:
    match = _ALLOW_NET_JSON_RE.search(f"@allowNet {raw}")
    if match:
        try:
            hosts = json.loads(match.group(1))
        except json.JSONDecodeError as exc:
            raise JSDocToolParserError(f"Tool {tool_name!r} has invalid @allowNet JSON") from exc
        if not isinstance(hosts, list) or not all(isinstance(host, str) for host in hosts):
            raise JSDocToolParserError(f"Tool {tool_name!r} @allowNet must be a string array")
        return hosts
    return [part.strip() for part in raw.split(",") if part.strip()]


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


def _normalize_network_allowlist(hosts: list[str], tool_name: str) -> tuple[str, ...]:
    field_name = f"Tool {tool_name!r} @allowNet"
    try:
        return tuple(validate_sandbox_network_allowlist(hosts, field_name=field_name))
    except ValueError as exc:
        raise JSDocToolParserError(str(exc)) from exc


__all__ = [
    "JSDocToolParserError",
    "ParsedIntegrationDependency",
    "ParsedSandboxTool",
    "ParsedToolModule",
    "infer_single_export_from_source",
    "parse_sandbox_tools_from_source",
    "validate_module_name",
]
