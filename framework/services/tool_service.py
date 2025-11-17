"""
Tool service for managing persistent user-created tools with tenant scoping.
"""
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
import sqlalchemy as sa

from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


@dataclass
class ToolData:
    """Data model for tool storage."""
    tool_id: str
    agent_id: str
    name: str
    description: str | None
    function_code: str
    configuration: dict[str, Any] = field(default_factory=dict)
    tenant_id: str | None = None
    created_by_user_id: str | None = None
    is_system_tool: bool = False
    tool_type: str = 'custom'
    created_at: datetime | None = None
    updated_at: datetime | None = None
    is_active: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if self.created_at is None:
            self.created_at = datetime.utcnow()
        if self.updated_at is None:
            self.updated_at = datetime.utcnow()


class ToolService:
    """Service for managing tools with tenant isolation."""

    @staticmethod
    async def create_tool(agent_id: str, tenant_id: str, user_id: str, name: str, description: str | None, function_code: str,
                          tags: list[str] | None = None, group: str | None = None, icon: str | None = None,
                          icon_type: str | None = None, icon_color: str | None = None, icon_variant: str | None = None, animation_type: str | None = None,
                          args_schema: dict[str, Any] | None = None, param_descriptions: dict[str, str] | None = None,
                          examples: list[dict[str, Any]] | None = None, secure_execution: bool = True,
                          execution_timeout: float | None = None, llm_usage: dict[str, Any] | None = None,
                          credentials: dict[str, Any] | None = None, require_approval: bool = False,
                          tool_type: str = 'custom') -> ToolData:
        """Create a new user tool (persistent, tenant-scoped)."""
        db = await get_database()
        tool_id = str(uuid.uuid4())
        
        # Build configuration dictionary
        configuration = {
            'tags': tags or [],
            'group': group,
            'icon': icon,
            'icon_type': icon_type,
            'icon_color': icon_color,
            'icon_variant': icon_variant,
            'animation_type': animation_type,
            'args_schema': args_schema,
            'param_descriptions': param_descriptions,
            'examples': examples or [],
            'secure_execution': secure_execution,
            'execution_timeout': execution_timeout,
            'llm_usage': llm_usage,
            'credentials': credentials,
            'require_approval': require_approval,
        }
        
        # Create tool data
        tool_data = ToolData(
            tool_id=tool_id,
            agent_id=agent_id,
            tenant_id=tenant_id,
            created_by_user_id=user_id,
            name=name,
            description=description,
            function_code=function_code,
            configuration=configuration,
            is_system_tool=False,
            tool_type=tool_type,
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
            is_active=True,
            metadata={'ui_created': True, 'created_via': 'api'},
        )
        
        # Save to database
        await ToolService._save_tool(tool_data)
        
        logger.info(f"Created persistent tool '{name}' (ID: {tool_id}) for agent {agent_id}, tenant {tenant_id}")
        return tool_data

    @staticmethod
    async def _save_tool(tool: ToolData) -> bool:
        """Save tool to database. API verified: postgresql v14+"""
        import json
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(sa.text("""
                INSERT INTO tools (tool_id, agent_id, tenant_id, created_by_user_id, name, description, function_code,
                                   configuration, is_system_tool, tool_type, created_at, updated_at, is_active, metadata)
                VALUES (:tool_id, :agent_id, :tenant_id, :created_by_user_id, :name, :description, :function_code,
                        :configuration::jsonb, :is_system_tool, :tool_type, :created_at, :updated_at, :is_active, :metadata::jsonb)
            """), {
                'tool_id': tool.tool_id, 'agent_id': tool.agent_id, 'tenant_id': tool.tenant_id,
                'created_by_user_id': tool.created_by_user_id, 'name': tool.name, 'description': tool.description,
                'function_code': tool.function_code, 'configuration': json.dumps(tool.configuration),
                'is_system_tool': tool.is_system_tool, 'tool_type': tool.tool_type, 'created_at': tool.created_at,
                'updated_at': tool.updated_at, 'is_active': tool.is_active, 'metadata': json.dumps(tool.metadata),
            })
            await session.commit()
        return True

    @staticmethod
    async def get_tool(tool_id: str) -> ToolData | None:
        """Get a tool by ID."""
        async with (await get_database()).async_session_factory() as session:
            result = await session.execute(sa.text("SELECT * FROM tools WHERE tool_id = :tool_id"), {'tool_id': tool_id})
            row = result.fetchone()
            return ToolService._row_to_tool_data(row) if row else None

    @staticmethod
    async def list_tools(agent_id: str | None = None, tenant_id: str | None = None, include_system: bool = True) -> list[ToolData]:
        """List tools with optional filtering."""
        conditions, params = [], {}
        if agent_id:
            conditions.append("agent_id = :agent_id")
            params['agent_id'] = agent_id
        if tenant_id:
            conditions.append("(tenant_id = :tenant_id OR is_system_tool = true)")
            params['tenant_id'] = tenant_id
        if not include_system:
            conditions.append("is_system_tool = false")
        conditions.append("is_active = true")
        
        where_clause = " AND ".join(conditions) if conditions else "1=1"
        async with (await get_database()).async_session_factory() as session:
            result = await session.execute(sa.text(f"SELECT * FROM tools WHERE {where_clause} ORDER BY created_at DESC"), params)
            return [ToolService._row_to_tool_data(row) for row in result.fetchall()]

    @staticmethod
    async def update_tool(tool_id: str, tenant_id: str, updates: dict[str, Any]) -> ToolData | None:
        """Update a tool (tenant ownership required)."""
        tool = await ToolService.get_tool(tool_id)
        if not tool:
            return None
        if tool.is_system_tool:
            raise PermissionError("Cannot edit system tools")
        if tool.tenant_id != tenant_id:
            raise PermissionError("Cannot edit tools from other tenants")
        
        set_parts = [f"{k} = :{k}" for k in updates.keys() if k not in ['tool_id', 'created_at', 'is_system_tool']]
        if not set_parts:
            return tool
        
        params = {**{k: v for k, v in updates.items() if k not in ['tool_id', 'created_at', 'is_system_tool']}, 
                  'tool_id': tool_id, 'updated_at': datetime.utcnow()}
        set_parts.append("updated_at = :updated_at")
        
        async with (await get_database()).async_session_factory() as session:
            await session.execute(sa.text(f"UPDATE tools SET {', '.join(set_parts)} WHERE tool_id = :tool_id"), params)
            await session.commit()
        logger.info(f"Updated tool '{tool.name}'")
        return await ToolService.get_tool(tool_id)

    @staticmethod
    async def delete_tool(tool_id: str, tenant_id: str) -> bool:
        """Delete a tool (tenant ownership required)."""
        tool = await ToolService.get_tool(tool_id)
        if not tool:
            return False
        if tool.is_system_tool:
            raise PermissionError("Cannot delete system tools")
        if tool.tenant_id != tenant_id:
            raise PermissionError("Cannot delete tools from other tenants")
        
        async with (await get_database()).async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM tools WHERE tool_id = :tool_id"), {'tool_id': tool_id})
            await session.commit()
        logger.info(f"Deleted tool '{tool.name}'")
        return True

    @staticmethod
    def _row_to_tool_data(row) -> ToolData:
        """Convert database row to ToolData."""
        import json
        return ToolData(
            tool_id=str(row.tool_id),
            agent_id=row.agent_id,
            tenant_id=str(row.tenant_id) if row.tenant_id else None,
            created_by_user_id=str(row.created_by_user_id) if row.created_by_user_id else None,
            name=row.name,
            description=row.description,
            function_code=row.function_code,
            configuration=row.configuration if isinstance(row.configuration, dict) else json.loads(row.configuration or '{}'),
            is_system_tool=row.is_system_tool,
            tool_type=row.tool_type,
            created_at=row.created_at,
            updated_at=row.updated_at,
            is_active=row.is_active,
            metadata=row.metadata if isinstance(row.metadata, dict) else json.loads(row.metadata or '{}'),
        )

