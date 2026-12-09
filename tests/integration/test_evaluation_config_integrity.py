"""Authored resource changes must stop an eval even when assignment IDs stay the same."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
import hashlib
import json
import os
import threading
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, text

from framework.database.connection import parse_database_url
from framework.database.migration_models import (
    Agent,
    AgentArtifacts,
    AgentKnowledgeBases,
    AgentSkills,
    AgentSubagents,
    AgentTools,
    ArtifactModel,
    KnowledgeBaseModel,
    PromptBlock,
    SkillFile,
    SkillModel,
    ToolModel,
)
from framework.database.postgresql import PostgreSQLDatabase
from framework.services import evaluation_config_integrity as integrity

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_configuration_redaction_releases_owned_lease_and_keeps_other_work_responsive(monkeypatch):
    config = parse_database_url(os.environ["DATABASE_URL"]).model_copy(update={"pool_size": 1, "max_overflow": 0})
    database = PostgreSQLDatabase(config)
    await database.initialize()
    agent_id = f"integrity-{uuid4().hex}"
    entered, release, expired = threading.Event(), threading.Event(), threading.Event()
    original = integrity._without_secrets

    def blocked_redaction(value, *, redact_strings=True):
        if redact_strings and isinstance(value, dict) and "registered_prompts" in value and not entered.is_set():
            entered.set()
            # A finite watchdog lets the old event-loop-blocking implementation fail
            # without hanging pytest. Positive execution releases this explicitly.
            if not release.wait(5):
                expired.set()
        return original(value, redact_strings=redact_strings)

    monkeypatch.setattr(integrity, "get_async_session", database.async_session_factory)
    monkeypatch.setattr(integrity, "_without_secrets", blocked_redaction)
    capture = None
    try:
        async with database.async_session_factory() as session, session.begin():
            session.add(Agent(id=agent_id, name=agent_id))
        capture = asyncio.create_task(integrity.capture_configuration(agent_id, "test-user"))
        assert await asyncio.to_thread(entered.wait, 5), "Capture did not reach redaction"
        assert not expired.is_set(), "Configuration CPU work blocked the event loop"
        assert not capture.done()
        # The same tenant has only one connection: this proves the capture's
        # owned lease is returned before CPU work, as well as loop responsiveness.
        async with asyncio.timeout(1):
            async with database.async_session_factory() as session:
                assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
        assert not expired.is_set()
        release.set()
        assert (await capture).agent_id == agent_id
    finally:
        release.set()
        if capture is not None:
            await capture
        async with database.async_session_factory() as session, session.begin():
            await session.execute(delete(Agent).where(Agent.id == agent_id))
        await database.close()


async def test_descendant_resource_edits_stop_continuation_without_operational_churn(monkeypatch):
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    monkeypatch.setattr(integrity.prompt_block_registry, "get_all_blocks", lambda: [])
    root_id, child_id = f"integrity-{uuid4().hex}", f"integrity-{uuid4().hex}"
    skill_id, tool_id, artifact_id, kb_id = [uuid4() for _ in range(4)]
    count = 0

    def count_queries(*_):
        nonlocal count
        count += 1

    try:
        async with database.async_session_factory() as session, session.begin():
            root, child = Agent(id=root_id, name=root_id), Agent(id=child_id, name=child_id)
            skill = SkillModel(id=skill_id, name=uuid4().hex, description="test", body="Original")
            endpoint = "https://example.test/original?api_key=fixture-original"
            tool_configuration = {
                "credentials": "first",
                "endpoint": endpoint,
                "args_schema": {"type": "object", "properties": {"token": {"type": "string", "minLength": 1}}},
            }
            tool = ToolModel(
                id=tool_id,
                name=uuid4().hex,
                source="custom",
                function_code="password='x'\nreturn '/original'",
                configuration=tool_configuration,
            )
            artifact = ArtifactModel(
                id=artifact_id, name=uuid4().hex, description="test", label="Test", body="Original"
            )
            kb = KnowledgeBaseModel(id=kb_id, name=uuid4().hex, config={"search_limit": 4})
            session.add_all([root, child, skill, tool, artifact, kb])
            await session.flush()
            support = SkillFile(skill_id=skill_id, path="references/check.md", content="Original")
            prompt = PromptBlock(name=f"block_{uuid4().hex}", owner_agent_id=child_id, body="Original")
            relation = AgentSubagents(parent_id=root_id, child_id=child_id)
            session.add_all(
                [
                    support,
                    prompt,
                    relation,
                    AgentSkills(agent_id=child_id, skill_id=skill_id),
                    AgentTools(agent_id=child_id, tool_id=tool_id),
                    AgentArtifacts(agent_id=child_id, artifact_id=artifact_id),
                    AgentKnowledgeBases(agent_id=child_id, knowledge_base_id=kb_id),
                ]
            )
            await session.flush()

            @asynccontextmanager
            async def owned_session():
                yield session

            monkeypatch.setattr(integrity, "get_async_session", owned_session)
            event.listen(database.engine.sync_engine, "before_cursor_execute", count_queries)
            captured = await integrity.capture_configuration(root_id, "test-user", session=session)
            assert session.in_transaction()
            original = captured.fingerprint
            assert count == 1
            legacy_definition = (
                await session.execute(integrity._CONFIGURATION_QUERY, {"agent_id": root_id, "user_id": "test-user"})
            ).scalar_one()
            legacy_definition["registered_prompts"] = []
            legacy_hash = hashlib.sha256(
                json.dumps(
                    integrity._without_secrets(legacy_definition, redact_strings=False),
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                ).encode()
            ).hexdigest()
            assert await integrity.configuration_fingerprint(root_id, "test-user") == legacy_hash
            assert original != legacy_hash
            await integrity.require_configuration_fingerprint(root_id, "test-user", legacy_hash)
            assert captured.counts.sub_agents == 1
            assert captured.counts.tools == 0
            assert captured.counts.skills == 0
            assert "credentials" not in str(captured.definition)
            assert "fixture-original" not in str(captured.definition)
            assert "password='x'" not in str(captured.definition)
            assert "return '/original'" in captured.definition["tools"][0]["function_code"]
            assert "definition" not in captured.summary().model_dump()
            await integrity.require_configuration_fingerprint(root_id, "test-user", original, snapshot=True)
            for row, field, changed in [
                (child, "verbosity", "high"),
                (child, "extra_metadata", {"require_approval": True}),
                (skill, "body", "Changed"),
                (support, "content", "Changed"),
                (prompt, "body", "Changed"),
                (artifact, "body", "Changed"),
                (kb, "config", {"search_limit": 8}),
                (tool, "configuration", {"args_schema": {"type": "object"}}),
                (
                    tool,
                    "configuration",
                    {
                        **tool_configuration,
                        "args_schema": {"type": "object", "properties": {"token": {"type": "string", "minLength": 2}}},
                    },
                ),
                (
                    tool,
                    "configuration",
                    {"credentials": "first", "endpoint": endpoint.replace("/original", "/changed")},
                ),
                (relation, "archived_at", datetime.now(UTC)),
            ]:
                previous = getattr(row, field)
                setattr(row, field, changed)
                await session.flush()
                with pytest.raises(ValueError, match="assigned resources changed"):
                    await integrity.require_configuration_fingerprint(root_id, "test-user", original, snapshot=True)
                setattr(row, field, previous)
                await session.flush()
                assert (await integrity.capture_configuration(root_id, "test-user")).fingerprint == original
            tool.configuration = {
                **tool_configuration,
                "credentials": "rotated",
                "endpoint": endpoint.replace("fixture-original", "fixture-rotated"),
            }
            child.extra_metadata = {"last_used": "now"}
            await session.flush()
            await integrity.require_configuration_fingerprint(root_id, "test-user", original, snapshot=True)
            with pytest.raises(ValueError, match="no preserved agent configuration"):
                await integrity.require_configuration_fingerprint(root_id, "test-user", None)
            with pytest.raises(ValueError, match="no longer exists"):
                await integrity.configuration_fingerprint("missing-agent", "test-user")
            await session.rollback()
    finally:
        if database.engine is not None:
            event.remove(database.engine.sync_engine, "before_cursor_execute", count_queries)
        await database.close()
