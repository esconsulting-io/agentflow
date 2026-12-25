"""Validate and persist imported MCP definitions without constructing executable tools."""

import json
from typing import Any
import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.approval_config import validate_approval_timeout_seconds
from agentflow_core.catalog.tool_reads import ToolCatalogReader
from agentflow_core.mcp_contract import parse_mcp_tool_configuration
from agentflow_core.models.tool_data import ToolData
from agentflow_core.tool_auth import validate_tool_execution_policy
from agentflow_core.tool_catalog import (
    BOUND_ARGUMENTS_KEY,
    LOCKED_ARGUMENTS_KEY,
    MCP_SERVER_TOOL_SOURCE,
)
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.json_types import JsonObject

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


def _approval_timeout_from_config(config: dict[str, Any]) -> int | None:
    return validate_approval_timeout_seconds(
        config.get("approval_timeout"),
        field_name="configuration.approval_timeout",
    )


def validate_mcp_tool_configuration(function_code: Any, configuration: dict[str, Any]) -> None:
    if function_code is not None:
        raise ValueError("MCP tools must persist function_code=NULL")
    extras = sorted(set(configuration) - _MCP_TOOL_CONFIGURATION_KEYS)
    if extras:
        raise ValueError(f"Unsupported MCP tool configuration keys: {extras}")
    execution_timeout = configuration.get("execution_timeout")
    if execution_timeout is not None and (
        isinstance(execution_timeout, bool) or not isinstance(execution_timeout, int | float) or execution_timeout <= 0
    ):
        raise ValueError("MCP tool configuration.execution_timeout must be a positive number")
    _approval_timeout_from_config(configuration)
    parse_mcp_tool_configuration(configuration)


class ToolPersistence(ToolCatalogReader):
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
        validate_mcp_tool_configuration(None, configuration)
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
