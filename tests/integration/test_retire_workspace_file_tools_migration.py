"""PostgreSQL proof for the retired file and KB-catalog tool migration (0264).

A disposable database is migrated to the previous revision, seeded with the assignments and prompt compositions a
tenant holds before the split, then upgraded through the joined retirement head.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sys
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from agentflow_core.database.connection import parse_database_url
from agentflow_core.database.migration_models import PromptConfig
from agentflow_core.database.tenant_provisioning import TenantProvisioner

pytestmark = [pytest.mark.integration, pytest.mark.database]

_PREVIOUS_REVISION = "0277_reuse_inactive_catalog_names"
_MIGRATION_REVISION = "0278_retire_workspace_file_tools"
_KB_MARKER = {"_managed_by_kb_capability": True}


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


@asynccontextmanager
async def _disposable_migration_database():
    database_name = f"migration-test-retired-file-tools-{uuid.uuid4().hex[:10]}"
    provisioner = TenantProvisioner()
    assert await provisioner.create_database(database_name)
    database_url = sa.engine.make_url(_sync_url()).set(database=database_name).render_as_string(hide_password=False)
    try:
        yield database_url
    finally:
        await provisioner.deprovision_tenant(database_name, force=True, deprovision_s3_bucket=False)


async def _alembic(database_url: str, revision: str) -> None:
    root = Path(__file__).parents[2]
    env = os.environ.copy()
    env["DATABASE_URL"] = database_url
    env["PYTHON_DOTENV_DISABLED"] = "1"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "alembic",
        "-c",
        str(root / "alembic.ini"),
        "upgrade",
        revision,
        cwd=root,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == 0, (stdout + stderr).decode(errors="replace")


def _seed(session: Session) -> dict[str, uuid.UUID]:
    # Seed the pre-upgrade schema without asking the current ORM to return newer columns.
    agents = sa.Table("agents", sa.MetaData(), autoload_with=session.connection())
    session.execute(
        agents.insert(),
        [
            {"id": agent_id, "name": f"agent-{agent_id}", "description": agent_id, "is_system_agent": False}
            for agent_id in ("custom", "lanes", "system", "no-kb-tool", "conflict")
        ],
    )
    tools = {
        name: uuid.uuid4()
        for name in (
            "read_file",
            "list_directory",
            "list_knowledge_bases",
            "search_attachments",
            "write_file",
            "edit_file",
        )
    }
    configurations = {
        "write_file": {"require_approval": True, "approval_timeout": 300, "icon": "document_text"},
        "edit_file": {"require_approval": False, "icon": "pencil_square"},
    }
    for name, tool_id in tools.items():
        # The ORM maps the head schema; this database sits at the migration's parent revision.
        session.execute(
            sa.text(
                "INSERT INTO tools (id, name, source, configuration) "
                "VALUES (:id, :name, 'system', CAST(:configuration AS jsonb))"
            ),
            {"id": tool_id, "name": name, "configuration": json.dumps(configurations.get(name, {}))},
        )
    session.flush()

    def assign(agent_id: str, tool: str, *, source: str, active: bool = True, config: dict | None = None) -> None:
        # Raw SQL: the head ORM maps agent_tools.archived_at, which this parent-revision schema does not have yet.
        session.execute(
            sa.text(
                "INSERT INTO agent_tools (agent_id, tool_id, assignment_source, is_active, config) "
                "VALUES (:agent_id, :tool_id, :source, :active, CAST(:config AS jsonb))"
            ),
            {
                "agent_id": agent_id,
                "tool_id": tools[tool],
                "source": source,
                "active": active,
                "config": json.dumps(config or {}),
            },
        )

    assign("custom", "read_file", source="user", config={"require_approval": True})
    assign("custom", "list_directory", source="user", active=False)
    assign("custom", "list_knowledge_bases", source="user")
    assign("custom", "write_file", source="user", config={"require_approval": True})
    assign("lanes", "read_file", source="system_default")
    assign("lanes", "list_knowledge_bases", source="system_default", config=_KB_MARKER)
    assign("system", "list_knowledge_bases", source="system_default", config=_KB_MARKER)
    assign("conflict", "list_directory", source="user")
    assign("conflict", "search_attachments", source="user", active=False)

    compositions = {
        "custom": ("tenant_custom", ["execution_protocol", "available_artifacts", "available_skills"]),
        "lanes": ("tenant_custom", ["execution_protocol", "turn_reminder"]),
        "system": ("system_default", ["execution_protocol", "available_artifacts"]),
        "no-kb-tool": ("tenant_custom", ["execution_protocol", "available_artifacts"]),
    }
    for agent_id, (source, block_ids) in compositions.items():
        session.add(PromptConfig(agent_id=agent_id, block_ids=block_ids, configuration_source=source, revision=3))
    prompt_blocks = sa.Table("prompt_blocks", sa.MetaData(), autoload_with=session.connection())
    session.execute(
        prompt_blocks.insert(),
        [
            {
                "name": name,
                "owner_agent_id": "lanes",
                "block_type": "static",
                "message": message,
                "tags": tags,
                "body": "body",
            }
            for name, message, tags in (
                ("execution_protocol", "system", []),
                ("turn_reminder", "user", ["reminder"]),
            )
        ],
    )
    return tools


async def test_upgrade_carries_assignments_and_the_kb_catalog_onto_the_successors() -> None:
    """Fails when the migration drops or rewrites an assignment's source, state or config, leaves a user-configured
    agent without a KB catalog, keeps KB-capability rows for the retired tool, deletes a tools row, or keeps the
    approval default on write_file."""
    async with _disposable_migration_database() as database_url:
        await _alembic(database_url, _PREVIOUS_REVISION)
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with Session(engine) as session:
            tools = _seed(session)
            session.commit()

        await _alembic(database_url, _MIGRATION_REVISION)

        with engine.connect() as connection:
            tool_rows = {
                row.name: row
                for row in connection.execute(sa.text("SELECT id, name, source, is_active, configuration FROM tools"))
            }
            assignments = {
                (row.agent_id, row.name): (row.assignment_source, row.is_active, row.config)
                for row in connection.execute(
                    sa.text(
                        "SELECT at.agent_id, t.name, at.assignment_source, at.is_active, at.config "
                        "FROM agent_tools at JOIN tools t ON t.id = at.tool_id"
                    )
                )
            }
            compositions = {
                row.agent_id: (row.block_ids, row.revision)
                for row in connection.execute(sa.text("SELECT agent_id, block_ids, revision FROM prompt_configs"))
            }
        engine.dispose()

    assert {name: tool_rows[name].id for name in tools} == tools
    assert (tool_rows["read_attachment"].source, tool_rows["read_attachment"].is_active) == ("system", True)
    assert assignments == {
        ("custom", "read_file"): ("user", True, {"require_approval": True}),
        ("custom", "read_attachment"): ("user", True, {"require_approval": True}),
        ("custom", "list_directory"): ("user", False, {}),
        ("custom", "search_attachments"): ("user", False, {}),
        ("custom", "list_knowledge_bases"): ("user", True, {}),
        ("custom", "write_file"): ("user", True, {"require_approval": True}),
        ("lanes", "read_file"): ("system_default", True, {}),
        ("lanes", "read_attachment"): ("system_default", True, {}),
        ("conflict", "list_directory"): ("user", True, {}),
        ("conflict", "search_attachments"): ("user", False, {}),
    }
    assert compositions == {
        "custom": (["execution_protocol", "available_artifacts", "available_knowledge_bases", "available_skills"], 4),
        "lanes": (["execution_protocol", "available_knowledge_bases", "turn_reminder"], 4),
        "system": (["execution_protocol", "available_artifacts"], 3),
        "no-kb-tool": (["execution_protocol", "available_artifacts"], 3),
    }
    assert tool_rows["write_file"].configuration == {"icon": "document_text"}
    assert tool_rows["edit_file"].configuration == {"require_approval": False, "icon": "pencil_square"}
