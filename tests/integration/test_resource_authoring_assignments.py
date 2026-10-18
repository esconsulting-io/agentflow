"""The former MainAgent grants are retired without changing other resources."""

import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from framework.agents.resource_authoring import AUTHORING_ARTIFACT_TYPES, AUTHORING_SKILL_NAMES
from framework.artifacts.defaults import artifact_id_for
from framework.database._agent_catalog_mixin import _AgentCatalogMixin
from framework.skills.defaults import skill_id_for

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


async def test_retiring_main_authoring_grants_is_targeted_and_idempotent():
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.connect() as connection:
            await connection.execute(
                text("CREATE TEMP TABLE agents (id text PRIMARY KEY, name text, is_system_agent boolean)")
            )
            for table, column in (("agent_skills", "skill_id"), ("agent_artifacts", "artifact_id")):
                await connection.execute(
                    text(
                        f"CREATE TEMP TABLE {table} (agent_id text, {column} uuid, is_active boolean DEFAULT true, "
                        "assignment_source text DEFAULT 'user', PRIMARY KEY (agent_id, " + column + "))"
                    )
                )
            await connection.execute(
                text("INSERT INTO agents VALUES ('main', 'MainAgent', true), ('other', 'OtherAgent', true)")
            )
            for table, column, ids in (
                ("agent_skills", "skill_id", [skill_id_for(name) for name in AUTHORING_SKILL_NAMES]),
                ("agent_artifacts", "artifact_id", [artifact_id_for(name) for name in AUTHORING_ARTIFACT_TYPES]),
            ):
                await connection.execute(
                    text(f"INSERT INTO {table} (agent_id, {column}) VALUES (:agent_id, CAST(:resource_id AS uuid))"),
                    [
                        {"agent_id": agent_id, "resource_id": resource_id}
                        for agent_id in ("main", "other")
                        for resource_id in ids
                    ],
                )
                await connection.execute(
                    text(f"INSERT INTO {table} (agent_id, {column}) VALUES ('main', CAST(:id AS uuid))"),
                    {"id": str(uuid.uuid4())},
                )
            await connection.commit()
            catalog = _AgentCatalogMixin()
            catalog.async_session_factory = async_sessionmaker(connection, expire_on_commit=False)
            for _ in range(2):
                await catalog.remove_main_agent_authoring_assignments()
                for table in ("agent_skills", "agent_artifacts"):
                    counts = dict(
                        (
                            await connection.execute(
                                text(f"SELECT agent_id, COUNT(*) FROM {table} WHERE is_active GROUP BY agent_id")
                            )
                        ).all()
                    )
                    assert counts == {"main": 1, "other": 3}
                    assert (await connection.execute(text(f"SELECT COUNT(*) FROM {table}"))).scalar_one() == 7
    finally:
        await engine.dispose()
