"""
Tool Service

Business logic for managing persistent user-created tools.
Handles creation, updates, deletion with tenant scoping and access control.
"""

import uuid
from datetime import datetime
from typing import Any
import sqlalchemy as sa

from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class ToolData:
    """Data model for tool storage."""
    
    def __init__(
        self,
        tool_id: str,
        agent_id: str,
        name: str,
        description: str | None,
        function_code: str,
        configuration: dict[str, Any] | None = None,
        tenant_id: str | None = None,
        created_by_user_id: str | None = None,
        is_system_tool: bool = False,
        tool_type: str = 'custom',
        created_at: datetime | None = None,
        updated_at: datetime | None = None,
        is_active: bool = True,
        metadata: dict[str, Any] | None = None,
    ):
        self.tool_id = tool_id
        self.agent_id = agent_id
        self.tenant_id = tenant_id
        self.created_by_user_id = created_by_user_id
        self.name = name
        self.description = description
        self.function_code = function_code
        self.configuration = configuration or {}
        self.is_system_tool = is_system_tool
        self.tool_type = tool_type
        self.created_at = created_at or datetime.utcnow()
        self.updated_at = updated_at or datetime.utcnow()
        self.is_active = is_active
        self.metadata = metadata or {}


class ToolService:
    """Service for managing tools with tenant isolation."""

    @staticmethod
    async def create_tool(
        agent_id: str,
        tenant_id: str,
        user_id: str,
        name: str,
        description: str | None,
        function_code: str,
        tags: list[str] | None = None,
        group: str | None = None,
        icon: str | None = None,
        icon_color: str | None = None,
        icon_variant: str | None = None,
        animation_type: str | None = None,
        args_schema: dict[str, Any] | None = None,
        param_descriptions: dict[str, str] | None = None,
        examples: list[dict[str, Any]] | None = None,
        secure_execution: bool = True,
        execution_timeout: float | None = None,
        llm_usage: dict[str, Any] | None = None,
        credentials: dict[str, Any] | None = None,
        require_approval: bool = False,
        tool_type: str = 'custom',
    ) -> ToolData:
        """
        Create a new user tool (persistent, tenant-scoped).
        
        Args:
            agent_id: Agent UUID (usually MainAgent)
            tenant_id: Tenant UUID
            user_id: Creating user UUID
            name: Tool name
            description: Tool description
            function_code: Python function code
            (other configuration parameters)
            
        Returns:
            Created ToolData
        """
        db = await get_database()
        
        # Generate new tool ID
        tool_id = str(uuid.uuid4())
        
        # Build configuration dictionary
        configuration = {
            'tags': tags or [],
            'group': group,
            'icon': icon,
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
        """Save tool to database."""
        db = await get_database()
        
        async with db.async_session_factory() as session:
            insert_stmt = sa.text("""
                INSERT INTO tools (
                    tool_id, agent_id, tenant_id, created_by_user_id,
                    name, description, function_code, configuration,
                    is_system_tool, tool_type, created_at, updated_at, is_active, metadata
                ) VALUES (
                    :tool_id, :agent_id, :tenant_id, :created_by_user_id,
                    :name, :description, :function_code, :configuration::jsonb,
                    :is_system_tool, :tool_type, :created_at, :updated_at, :is_active, :metadata::jsonb
                )
            """)
            
            import json
            await session.execute(insert_stmt, {
                'tool_id': tool.tool_id,
                'agent_id': tool.agent_id,
                'tenant_id': tool.tenant_id,
                'created_by_user_id': tool.created_by_user_id,
                'name': tool.name,
                'description': tool.description,
                'function_code': tool.function_code,
                'configuration': json.dumps(tool.configuration),
                'is_system_tool': tool.is_system_tool,
                'tool_type': tool.tool_type,
                'created_at': tool.created_at,
                'updated_at': tool.updated_at,
                'is_active': tool.is_active,
                'metadata': json.dumps(tool.metadata),
            })
            await session.commit()
        
        return True

    @staticmethod
    async def get_tool(tool_id: str) -> ToolData | None:
        """Get a tool by ID."""
        db = await get_database()
        
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text("SELECT * FROM tools WHERE tool_id = :tool_id"),
                {'tool_id': tool_id}
            )
            row = result.fetchone()
            
            if not row:
                return None
            
            return ToolService._row_to_tool_data(row)

    @staticmethod
    async def list_tools(
        agent_id: str | None = None,
        tenant_id: str | None = None,
        include_system: bool = True,
    ) -> list[ToolData]:
        """
        List tools with optional filtering.
        
        Args:
            agent_id: Filter by agent (optional)
            tenant_id: Filter by tenant (optional)
            include_system: Include system tools (default True)
            
        Returns:
            List of ToolData
        """
        db = await get_database()
        
        conditions = []
        params = {}
        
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
        
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text(f"SELECT * FROM tools WHERE {where_clause} ORDER BY created_at DESC"),
                params
            )
            rows = result.fetchall()
            
            return [ToolService._row_to_tool_data(row) for row in rows]

    @staticmethod
    async def update_tool(
        tool_id: str,
        tenant_id: str,
        updates: dict[str, Any],
    ) -> ToolData | None:
        """
        Update a tool (tenant ownership required).
        
        Args:
            tool_id: Tool UUID
            tenant_id: Tenant UUID (for ownership verification)
            updates: Dictionary of fields to update
            
        Returns:
            Updated ToolData or None if not found/not authorized
        """
        db = await get_database()
        
        # Get tool and verify ownership
        tool = await ToolService.get_tool(tool_id)
        if not tool:
            return None
        
        # Can't edit system tools
        if tool.is_system_tool:
            raise PermissionError("Cannot edit system tools")
        
        # Verify tenant ownership
        if tool.tenant_id != tenant_id:
            raise PermissionError("Cannot edit tools from other tenants")
        
        # Build SET clause
        set_parts = []
        params = {'tool_id': tool_id}
        
        for key, value in updates.items():
            if key not in ['tool_id', 'created_at', 'is_system_tool']:
                set_parts.append(f"{key} = :{key}")
                params[key] = value
        
        if not set_parts:
            return tool
        
        # Always update timestamp
        set_parts.append("updated_at = :updated_at")
        params['updated_at'] = datetime.utcnow()
        
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(f"UPDATE tools SET {', '.join(set_parts)} WHERE tool_id = :tool_id"),
                params
            )
            await session.commit()
        
        logger.info(f"Updated tool '{tool.name}' (ID: {tool_id})")
        return await ToolService.get_tool(tool_id)

    @staticmethod
    async def delete_tool(
        tool_id: str,
        tenant_id: str,
    ) -> bool:
        """
        Delete a tool (tenant ownership required).
        
        Args:
            tool_id: Tool UUID
            tenant_id: Tenant UUID (for ownership verification)
            
        Returns:
            True if deleted, False if not found
            
        Raises:
            PermissionError: If trying to delete system tool or other tenant's tool
        """
        db = await get_database()
        
        # Get tool and verify ownership
        tool = await ToolService.get_tool(tool_id)
        if not tool:
            return False
        
        # Can't delete system tools
        if tool.is_system_tool:
            raise PermissionError("Cannot delete system tools")
        
        # Verify tenant ownership
        if tool.tenant_id != tenant_id:
            raise PermissionError("Cannot delete tools from other tenants")
        
        # Delete from database
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("DELETE FROM tools WHERE tool_id = :tool_id"),
                {'tool_id': tool_id}
            )
            await session.commit()
        
        logger.info(f"Deleted tool '{tool.name}' (ID: {tool_id})")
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


# Global service instance
_tool_service: ToolService | None = None


async def get_tool_service() -> ToolService:
    """Get the global tool service instance."""
    global _tool_service
    
    if _tool_service is None:
        _tool_service = ToolService()
    
    return _tool_service

