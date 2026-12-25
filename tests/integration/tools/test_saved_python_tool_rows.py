"""Migration 0337 archives saved Python function_code tools so tenant tool catalogs load without them."""

from __future__ import annotations

from datetime import datetime
import importlib
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core._migration_imports import migration_imports
from agentflow_core.bootstrap.tenant_tools import create_tenant_tool_state
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Agent, AgentTools, ToolModel
from agentflow_core.tools import tenant_registry as registry_module
from agentflow_core.tools.persistence import UnsupportedPythonToolError
from agentflow_core.tools.tool_service import ToolService, tool_runtime_from_data

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_migration_archives_python_function_code_tools_and_the_catalog_loads(processing_tenant, monkeypatch):
    monkeypatch.setattr(registry_module, "AGENTFLOW_RUNTIME_CATALOG_SYNC_ENABLED", False)
    with migration_imports():
        migration = importlib.import_module(
            "agentflow_core.migrations.versions.0337_archive_python_function_code_tools"
        )
    with migration_imports():
        sandbox_mode_rename = importlib.import_module("agentflow_core.migrations.versions.0501_sandbox_mode_sugarbun")
    suffix = uuid.uuid4().hex[:8]
    agent_id = f"agent-{suffix}"
    python_id, javascript_id = uuid.uuid4(), uuid.uuid4()
    python_name, javascript_name = f"legacy_python_{suffix}", f"javascript_echo_{suffix}"
    saved_at = datetime(2026, 1, 1)
    db = await get_database()
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_id, is_system_agent=False))
        session.add_all(
            [
                ToolModel(
                    is_public=True,
                    id=python_id,
                    name=python_name,
                    description="Saved before Python function-code tools were retired.",
                    source="custom",
                    function_code="def legacy_python(value: str) -> dict:\n    return {'value': value}\n",
                    configuration={"sandbox_mode": "auto", "parameters": {}},
                    created_at=saved_at,
                    updated_at=saved_at,
                ),
                ToolModel(
                    is_public=True,
                    id=javascript_id,
                    name=javascript_name,
                    description="Echo a value.",
                    source="custom",
                    function_code=f"export function {javascript_name}(value) {{\n  return {{ value }};\n}}\n",
                    configuration={"sandbox_mode": "deno", "export_name": javascript_name, "parameters": {}},
                    created_at=saved_at,
                    updated_at=saved_at,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                AgentTools(agent_id=agent_id, tool_id=python_id),
                AgentTools(agent_id=agent_id, tool_id=javascript_id),
            ]
        )
        await session.commit()

    async with db.engine.begin() as connection:

        def upgrade(bind):
            # 0337 keeps the JavaScript row because it says ``deno``; 0385 then renames that value.
            operations = Operations(MigrationContext.configure(bind))
            monkeypatch.setattr(migration, "op", operations)
            migration.upgrade()
            monkeypatch.setattr(sandbox_mode_rename, "op", operations)
            sandbox_mode_rename.upgrade()

        await connection.run_sync(upgrade)

    archived = await ToolService.get_tool(str(python_id))
    assert archived is not None
    assert archived.available is False
    assert archived.archived_at is not None
    assert archived.configuration["disabled_reason"] == "python_function_code_retired"
    with pytest.raises(UnsupportedPythonToolError, match=f"Tool '{python_name}' is a saved Python function-code tool"):
        tool_runtime_from_data(archived)

    kept = await ToolService.get_tool(str(javascript_id))
    assert kept is not None
    assert (kept.available, kept.archived_at) == (True, None)
    assert "disabled_reason" not in kept.configuration

    async with db.async_session_factory() as session:
        assigned = (
            await session.execute(sa.text("SELECT tool_id FROM agent_tools WHERE agent_id = :id"), {"id": agent_id})
        ).scalars()
        assert {str(tool_id) for tool_id in assigned} == {str(javascript_id)}

    state = create_tenant_tool_state()
    await state.ensure_loaded()
    assert state.get_user_tool(python_name) is None
    loaded = state.get_user_tool(javascript_name)
    assert loaded is not None and loaded.sandbox_mode == "sugarbun"
