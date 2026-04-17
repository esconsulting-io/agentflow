"""
Tool service for managing persistent user-created tools.
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
import uuid

import sqlalchemy as sa

from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.utils.datetime_utils import utc_now_naive

logger = get_logger()


@dataclass
class ToolData:
    """Data model for tool storage.

    Note: agent_id was removed from the tools table in migration 033.
    Tool-agent assignments are now managed via the agent_tools junction table.
    """

    tool_id: str
    name: str
    description: str | None
    function_code: str
    configuration: dict[str, Any] = field(default_factory=dict)
    created_by_user_id: str | None = None  # Auth0 user ID
    is_system_tool: bool = False
    tool_type: str = "custom"
    created_at: datetime | None = None
    updated_at: datetime | None = None
    is_active: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if self.created_at is None:
            self.created_at = utc_now_naive()
        if self.updated_at is None:
            self.updated_at = utc_now_naive()


class ToolService:
    """Service for managing tools (database-per-tenant provides isolation)."""

    @staticmethod
    async def create_tool(
        agent_id: str,
        user_id: str,
        name: str,
        description: str | None,
        function_code: str,
        tags: list[str] | None = None,
        group: str | None = None,
        icon: str | None = None,
        icon_type: str | None = None,
        icon_color: str | None = None,
        icon_variant: str | None = None,
        animation_type: str | None = None,
        args_schema: dict[str, Any] | None = None,
        param_descriptions: dict[str, str] | None = None,
        secure_execution: bool = True,
        execution_timeout: float | None = None,
        llm_usage: dict[str, Any] | None = None,
        credentials: dict[str, Any] | None = None,
        require_approval: bool = False,
        tool_type: str = "custom",
    ) -> ToolData:
        """Create a new user tool."""
        await get_database()
        tool_id = str(uuid.uuid4())

        # Build configuration dictionary
        configuration = {
            "tags": tags or [],
            "group": group,
            "icon": icon,
            "icon_type": icon_type,
            "icon_color": icon_color,
            "icon_variant": icon_variant,
            "animation_type": animation_type,
            "args_schema": args_schema,
            "param_descriptions": param_descriptions,
            "secure_execution": secure_execution,
            "execution_timeout": execution_timeout,
            "llm_usage": llm_usage,
            "credentials": credentials,
            "require_approval": require_approval,
        }

        # Create tool data (agent_id stored in metadata for reference, junction table handles assignment)
        now = utc_now_naive()
        tool_data = ToolData(
            tool_id=tool_id,
            created_by_user_id=user_id,
            name=name,
            description=description,
            function_code=function_code,
            configuration=configuration,
            is_system_tool=False,
            tool_type=tool_type,
            created_at=now,
            updated_at=now,
            is_active=True,
            metadata={"ui_created": True, "created_via": "api", "created_for_agent": agent_id},
        )

        # Save to database
        await ToolService._save_tool(tool_data)

        logger.info(f"Created persistent tool '{name}' (ID: {tool_id}) for agent {agent_id}")
        return tool_data

    @staticmethod
    async def _save_tool(tool: ToolData) -> bool:
        """Save tool to database.

        Note: agent_id column was removed in migration 033.
        Tool-agent assignments are managed via the agent_tools junction table.
        """
        import json

        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("""
                INSERT INTO tools (
                    tool_id, created_by_user_id, name, description,
                    function_code, configuration, is_system_tool, tool_type,
                    created_at, updated_at, is_active, extra_metadata
                )
                VALUES (
                    :tool_id, :created_by_user_id, :name, :description,
                    :function_code, CAST(:configuration AS jsonb),
                    :is_system_tool, :tool_type, :created_at, :updated_at,
                    :is_active, CAST(:metadata AS jsonb)
                )
            """),
                {
                    "tool_id": tool.tool_id,
                    "created_by_user_id": tool.created_by_user_id,
                    "name": tool.name,
                    "description": tool.description,
                    "function_code": tool.function_code,
                    "configuration": json.dumps(tool.configuration),
                    "is_system_tool": tool.is_system_tool,
                    "tool_type": tool.tool_type,
                    "created_at": tool.created_at,
                    "updated_at": tool.updated_at,
                    "is_active": tool.is_active,
                    "metadata": json.dumps(tool.metadata),
                },
            )
            await session.commit()
        return True

    @staticmethod
    async def get_tool(tool_id: str) -> ToolData | None:
        """Get a tool by ID."""
        async with (await get_database()).async_session_factory() as session:
            result = await session.execute(
                sa.text("SELECT * FROM tools WHERE tool_id = :tool_id"), {"tool_id": tool_id}
            )
            row = result.fetchone()
            return ToolService._row_to_tool_data(row) if row else None

    @staticmethod
    async def list_tools(
        include_system: bool = True,
        *,
        limit: int = 1000,
        offset: int = 0,
    ) -> list[ToolData]:
        """List tools in tenant's database.

        Bounded by ``limit`` (default 1000) to prevent unbounded fetches
        when a tenant accumulates many user-created tools. Callers that
        need to iterate the full set must paginate via ``offset``.

        Note: To get tools for a specific agent, use the agent_tools junction table.
        """
        conditions: list[str] = []
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if not include_system:
            conditions.append("is_system_tool = false")
        conditions.append("is_active = true")

        where_clause = " AND ".join(conditions)
        async with (await get_database()).async_session_factory() as session:
            result = await session.execute(
                sa.text(
                    f"SELECT * FROM tools WHERE {where_clause} ORDER BY created_at DESC LIMIT :limit OFFSET :offset"
                ),
                params,
            )
            return [ToolService._row_to_tool_data(row) for row in result.fetchall()]

    @staticmethod
    async def update_tool(tool_id: str, updates: dict[str, Any]) -> ToolData | None:
        """Update a tool (database isolation ensures tenant ownership)."""
        tool = await ToolService.get_tool(tool_id)
        if not tool:
            return None
        if tool.is_system_tool:
            raise PermissionError("Cannot edit system tools")

        set_parts = [f"{k} = :{k}" for k in updates if k not in ["tool_id", "created_at", "is_system_tool"]]
        if not set_parts:
            return tool

        params = {
            **{k: v for k, v in updates.items() if k not in ["tool_id", "created_at", "is_system_tool"]},
            "tool_id": tool_id,
            "updated_at": utc_now_naive(),
        }
        set_parts.append("updated_at = :updated_at")

        async with (await get_database()).async_session_factory() as session:
            await session.execute(sa.text(f"UPDATE tools SET {', '.join(set_parts)} WHERE tool_id = :tool_id"), params)
            await session.commit()
        logger.info(f"Updated tool '{tool.name}'")
        return await ToolService.get_tool(tool_id)

    @staticmethod
    async def delete_tool(tool_id: str) -> bool:
        """Delete a tool (database isolation ensures tenant ownership)."""
        tool = await ToolService.get_tool(tool_id)
        if not tool:
            return False
        if tool.is_system_tool:
            raise PermissionError("Cannot delete system tools")

        async with (await get_database()).async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM tools WHERE tool_id = :tool_id"), {"tool_id": tool_id})
            await session.commit()
        logger.info(f"Deleted tool '{tool.name}'")
        return True

    @staticmethod
    def _row_to_tool_data(row) -> ToolData:
        """Convert database row to ToolData."""
        import json

        # Handle extra_metadata column (renamed from metadata in migration 030)
        metadata_value = getattr(row, "extra_metadata", None) or getattr(row, "metadata", None)
        return ToolData(
            tool_id=str(row.tool_id),
            created_by_user_id=str(row.created_by_user_id) if row.created_by_user_id else None,
            name=row.name,
            description=row.description,
            function_code=row.function_code,
            configuration=row.configuration
            if isinstance(row.configuration, dict)
            else json.loads(row.configuration or "{}"),
            is_system_tool=row.is_system_tool,
            tool_type=row.tool_type,
            created_at=row.created_at,
            updated_at=row.updated_at,
            is_active=row.is_active,
            metadata=metadata_value if isinstance(metadata_value, dict) else json.loads(metadata_value or "{}"),
        )
