"""Validate stored tool definitions and translate between tool rows and catalog records."""

import json
from typing import Any
import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.integrations.custom_api_models import parse_custom_api_tool_configuration
from framework.mcp_contract import parse_mcp_tool_configuration
from framework.models.approval_models import validate_approval_timeout_seconds
from framework.models.tool_data import ToolData
from framework.tool_catalog import (
    CUSTOM_TOOL_SOURCE,
    MCP_SERVER_TOOL_SOURCE,
    TOOLKIT_TOOL_SOURCE,
    ToolSource,
    validate_tool_source,
)
from framework.tools.argument_locks import (
    BOUND_ARGUMENTS_KEY,
    LOCKED_ARGUMENTS_KEY,
)
from framework.tools.auth import validate_tool_execution_policy
from framework.tools.tool import Tool
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.json_types import JsonObject

_MCP_TOOL_CONFIGURATION_KEYS: frozenset[str] = frozenset(
    {
        "animation_type",
        "auth",
        BOUND_ARGUMENTS_KEY,
        "display_name",
        "evictable",
        "execution_timeout",
        "group",
        "icon",
        "icon_color",
        "icon_variant",
        "integration_dependencies",
        LOCKED_ARGUMENTS_KEY,
        "mcp",
        "approval_timeout",
        "require_approval",
        "show_in_panel",
        "show_in_timeline",
        "timeline_source",
        "supports_async",
        "runtime_visibility",
        "tags",
    }
)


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


def _approval_timeout_from_config(config: dict[str, Any]) -> int | None:
    return validate_approval_timeout_seconds(
        config.get("approval_timeout"),
        field_name="configuration.approval_timeout",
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
        if function_code is not None:
            raise ValueError("MCP tools must persist function_code=NULL")
        extras = sorted(set(configuration) - _MCP_TOOL_CONFIGURATION_KEYS)
        if extras:
            raise ValueError(f"Unsupported MCP tool configuration keys: {extras}")
        execution_timeout = configuration.get("execution_timeout")
        if execution_timeout is not None and (
            isinstance(execution_timeout, bool)
            or not isinstance(execution_timeout, int | float)
            or execution_timeout <= 0
        ):
            raise ValueError("MCP tool configuration.execution_timeout must be a positive number")
        _approval_timeout_from_config(configuration)
        parse_mcp_tool_configuration(configuration)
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


class ToolPersistence:
    """Validate stored tool definitions and translate between tool rows and catalog records."""

    @staticmethod
    def build_mcp_tool(
        *,
        user_id: str,
        name: str,
        description: str | None,
        mcp_config: JsonObject,
        display_name: str | None = None,
        tags: list[str] | None = None,
        group: str | None = "MCP",
        icon: str | None = "plug-2",
        icon_color: str | None = None,
        icon_variant: str | None = None,
        animation_type: str | None = None,
        timeline_source: str | None = "mcp",
        show_in_timeline: bool = True,
        show_in_panel: bool = False,
        execution_timeout: float | None = 30.0,
        require_approval: bool = True,
        evictable: bool = False,
        auth: str | None = None,
        supports_async: bool = False,
        metadata: JsonObject | None = None,
        available: bool = False,
    ) -> ToolData:
        """Validate and build an imported MCP definition without database I/O."""
        if not isinstance(available, bool):
            raise ValueError("available must be a boolean")
        tool_auth = validate_tool_execution_policy(
            tool_name=name,
            auth=auth,
            supports_async=supports_async,
        )
        configuration = {
            "tags": tags or [],
            "group": group,
            "icon": icon,
            "icon_color": icon_color,
            "icon_variant": icon_variant,
            "animation_type": animation_type,
            "timeline_source": timeline_source,
            "show_in_timeline": show_in_timeline,
            "show_in_panel": show_in_panel,
            "execution_timeout": execution_timeout,
            "require_approval": require_approval,
            "evictable": evictable,
            "auth": tool_auth,
            "supports_async": supports_async,
            "display_name": display_name,
            "mcp": mcp_config,
        }
        _validate_tool_runtime_contract(
            name=name,
            description=description,
            function_code=None,
            configuration=configuration,
            source=MCP_SERVER_TOOL_SOURCE,
        )
        metadata_payload = {
            "ui_created": False,
            "created_via": "mcp_import",
            "version": 1,
        }
        metadata_payload.update(metadata or {})
        metadata_payload["version"] = int(metadata_payload.get("version") or 1)

        tool_id = str(uuid.uuid4())
        now = utc_now_aware()
        tool_data = ToolData(
            id=tool_id,
            created_by_user_id=user_id,
            name=name,
            description=description,
            function_code=None,
            configuration=configuration,
            source=MCP_SERVER_TOOL_SOURCE,
            created_at=now,
            updated_at=now,
            available=available,
            is_public=True,
            metadata=metadata_payload,
        )
        return tool_data

    @staticmethod
    async def insert_mcp_tools_in_session(session: AsyncSession, tools: list[ToolData]) -> None:
        """Insert validated MCP definitions in one statement; collisions fail the caller transaction."""
        if not tools:
            return
        rows = []
        for tool in tools:
            if tool.source != MCP_SERVER_TOOL_SOURCE:
                raise ValueError("Bulk MCP insertion requires MCP tools")
            if tool.created_at is None or tool.updated_at is None:
                raise ValueError("Bulk MCP insertion requires explicit creation and update timestamps")
            rows.append(
                {
                    "id": tool.id,
                    "created_by_user_id": tool.created_by_user_id,
                    "name": tool.name,
                    "description": tool.description,
                    "configuration": tool.configuration,
                    "created_at": tool.created_at.isoformat(),
                    "updated_at": tool.updated_at.isoformat(),
                    "available": tool.available,
                    "is_public": tool.is_public,
                    "metadata": tool.metadata,
                }
            )
        await session.execute(
            sa.text("""
                INSERT INTO tools (
                    id, created_by_user_id, name, description, function_code, configuration, source,
                    created_at, updated_at, available, is_public, archived_at, extra_metadata
                )
                SELECT id, created_by_user_id, name, description, NULL, configuration, 'mcp_server',
                    created_at, updated_at, available, is_public, NULL, metadata
                FROM jsonb_to_recordset(CAST(:tools AS jsonb)) AS imported(
                    id uuid, created_by_user_id text, name text, description text, configuration jsonb,
                    created_at timestamp, updated_at timestamp, available boolean, is_public boolean, metadata jsonb
                )
            """),
            {"tools": json.dumps(rows)},
        )

    @staticmethod
    def _row_to_tool_data(row) -> ToolData:
        """Convert database row to ToolData."""
        return ToolData(
            id=str(row.id),
            created_by_user_id=str(row.created_by_user_id) if row.created_by_user_id else None,
            name=row.name,
            description=row.description,
            function_code=row.function_code,
            configuration=row.configuration or {},
            source=validate_tool_source(row.source),
            created_at=row.created_at,
            updated_at=row.updated_at,
            available=row.available,
            is_public=row.is_public,
            archived_at=row.archived_at,
            metadata=row.extra_metadata or {},
        )
