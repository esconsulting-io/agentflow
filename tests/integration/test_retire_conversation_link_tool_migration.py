"""PostgreSQL proof for moving user-chosen ``get_current_conversation_link`` assignments onto the block."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

import pytest
import sqlalchemy as sa

from framework.database.connection import parse_database_url
from framework.database.tenant_provisioning import TenantProvisioner

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

_PREVIOUS_REVISION = "0278_retire_workspace_file_tools"
_MIGRATION_REVISION = "0279_retire_conversation_link_tool"
_RETIRED_TOOL_ID = str(uuid4())
_OTHER_TOOL_ID = str(uuid4())


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


@asynccontextmanager
async def _disposable_migration_database():
    database_name = f"migration-test-link-tool-{uuid4().hex[:10]}"
    provisioner = TenantProvisioner()
    assert await provisioner.create_database(database_name)
    database_url = sa.engine.make_url(_sync_url()).set(database=database_name).render_as_string(hide_password=False)
    try:
        yield database_url
    finally:
        await provisioner.deprovision_tenant(database_name, force=True, deprovision_s3_bucket=False)


async def _alembic_upgrade(database_url: str, revision: str) -> None:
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


def _seed(connection: sa.Connection) -> None:
    connection.execute(
        sa.text(
            "INSERT INTO tools (id, name, source, is_active) VALUES "
            "(CAST(:retired AS uuid), 'get_current_conversation_link', 'system', true), "
            "(CAST(:other AS uuid), 'read_conversation', 'system', true)"
        ),
        {"retired": _RETIRED_TOOL_ID, "other": _OTHER_TOOL_ID},
    )
    connection.execute(
        sa.text(
            "INSERT INTO agents (id, name, is_system_agent) VALUES "
            "('custom-with-note', 'Custom With Note', false), "
            "('custom-system-default', 'Custom System Default', false), "
            "('custom-already-selected', 'Custom Already Selected', false), "
            "('main', 'MainAgent', true), "
            "('emails', 'EmailsAgent', true)"
        )
    )
    connection.execute(
        sa.text(
            "INSERT INTO prompt_blocks (name, message, scope, mode, block_type, body) "
            "VALUES ('handoff_note', 'user', 'turn', 'real_time', 'static', 'Mention the handoff owner.')"
        )
    )
    configs = [
        ("custom-with-note", None, "tenant_custom", ["execution_protocol", "available_wiki", "handoff_note"]),
        ("custom-with-note", "user-1", "user_override", ["communication"]),
        ("custom-system-default", None, "system_default", ["execution_protocol"]),
        ("custom-already-selected", None, "tenant_custom", ["current_conversation"]),
        ("main", None, "tenant_custom", ["communication"]),
        ("emails", None, "tenant_custom", ["communication"]),
    ]
    for agent_id, user_id, source, block_ids in configs:
        connection.execute(
            sa.text(
                "INSERT INTO prompt_configs (agent_id, user_id, configuration_source, block_ids, revision) "
                "VALUES (:agent_id, :user_id, :source, CAST(:block_ids AS jsonb), 1)"
            ),
            {"agent_id": agent_id, "user_id": user_id, "source": source, "block_ids": json.dumps(block_ids)},
        )
    assignments = [
        ("custom-with-note", _RETIRED_TOOL_ID, "user"),
        ("custom-system-default", _RETIRED_TOOL_ID, "user"),
        ("custom-already-selected", _RETIRED_TOOL_ID, "user"),
        ("custom-with-note", _OTHER_TOOL_ID, "user"),
        ("main", _RETIRED_TOOL_ID, "system_default"),
        ("emails", _RETIRED_TOOL_ID, "user"),
    ]
    for agent_id, tool_id, source in assignments:
        connection.execute(
            sa.text(
                "INSERT INTO agent_tools (agent_id, tool_id, assignment_source) "
                "VALUES (:agent_id, CAST(:tool_id AS uuid), :source)"
            ),
            {"agent_id": agent_id, "tool_id": tool_id, "source": source},
        )


async def test_upgrade_moves_user_owned_link_tool_rows_onto_the_block() -> None:
    async with _disposable_migration_database() as database_url:
        await _alembic_upgrade(database_url, _PREVIOUS_REVISION)
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        with engine.begin() as connection:
            _seed(connection)

        await _alembic_upgrade(database_url, _MIGRATION_REVISION)

        with engine.connect() as connection:
            configs = {
                (row.agent_id, row.user_id): (row.block_ids, row.revision)
                for row in connection.execute(
                    sa.text("SELECT agent_id, user_id, block_ids, revision FROM prompt_configs")
                )
            }
            assignments = sorted(
                (row.agent_id, row.name, row.assignment_source)
                for row in connection.execute(
                    sa.text(
                        "SELECT agent_tools.agent_id, tools.name, agent_tools.assignment_source "
                        "FROM agent_tools JOIN tools ON tools.id = agent_tools.tool_id"
                    )
                )
            )
            tools = sorted(
                (row.name, row.is_active) for row in connection.execute(sa.text("SELECT name, is_active FROM tools"))
            )
        engine.dispose()

    assert configs == {
        ("custom-with-note", None): (
            ["execution_protocol", "available_wiki", "current_conversation", "handoff_note"],
            2,
        ),
        ("custom-with-note", "user-1"): (["communication", "current_conversation"], 2),
        ("custom-system-default", None): (["execution_protocol"], 1),
        ("custom-already-selected", None): (["current_conversation"], 1),
        ("main", None): (["communication"], 1),
        ("emails", None): (["communication", "current_conversation"], 2),
    }
    assert assignments == [
        ("custom-with-note", "read_conversation", "user"),
        ("main", "get_current_conversation_link", "system_default"),
    ]
    # 0278 (now the previous revision) seeds the retired file tools' successors by name.
    assert tools == [
        ("get_current_conversation_link", True),
        ("read_attachment", True),
        ("read_conversation", True),
        ("search_attachments", True),
    ]
