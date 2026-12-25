"""Read active catalog definitions without constructing executable tools."""

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.connection import get_database
from agentflow_core.models.tool_data import ToolData
from agentflow_core.tool_catalog import validate_tool_source
from agentflow_core.utils.db_session import session_scope


class ToolCatalogReader:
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

    @staticmethod
    async def list_tools_by_names(tool_names: list[str], *, session: AsyncSession | None = None) -> list[ToolData]:
        """Return active catalog tools in requested order using one tenant session."""
        if not tool_names:
            return []
        db = None if session is not None else await get_database()
        async with session_scope(db, session) as scoped:
            result = await scoped.execute(
                sa.text(
                    "SELECT * FROM tools WHERE name = ANY(CAST(:tool_names AS text[])) "
                    "AND available = true AND archived_at IS NULL"
                ),
                {"tool_names": tool_names},
            )
            tools_by_name = {tool.name: tool for tool in map(ToolCatalogReader._row_to_tool_data, result.fetchall())}
        return [tools_by_name[name] for name in tool_names if name in tools_by_name]
