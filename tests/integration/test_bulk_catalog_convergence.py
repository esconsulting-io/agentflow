"""Convergence scales by chunk, preserves tenant decisions, and is atomic."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import math
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from agentflow_core.artifacts.defaults import ArtifactDefault
from agentflow_core.bootstrap.resource_catalog import sync_resource_defaults
from agentflow_core.bootstrap.tenant_bootstrap import _sync_prompt_defaults, _sync_sub_agent_counts
from agentflow_core.bootstrap.tenant_tools import create_tenant_tool_state
from agentflow_core.database.catalog_locks import acquire_locks, agent_lock_key
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.migration_models import Agent, PromptBlock, PromptConfig, SkillModel
from agentflow_core.database.prompt_store import PromptStore
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.tools.registry import CodeToolSnapshot, tool_registry
from agentflow_core.tools.tool import Tool
from tests.fixtures.skills import build_skill_default
from tests.integration.test_agent_model_access_removal import wait_until_blocked

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def _wait_until_blocked(observer, waiter_pid, blocker_pid):
    """Return the waiter's lock wait event once Postgres reports it blocked by the blocker."""
    async with asyncio.timeout(5):
        while True:
            row = (
                await observer.execute(
                    text(
                        "SELECT CAST(:blocker AS integer) = ANY(pg_blocking_pids(:waiter)) AS blocked, "
                        "(SELECT wait_event FROM pg_stat_activity WHERE pid = :waiter) AS wait_event"
                    ),
                    {"waiter": waiter_pid, "blocker": blocker_pid},
                )
            ).one()
            await observer.commit()
            # A waiter joins the lock queue just before it publishes its wait event, so "blocked" alone can read NULL.
            if row.blocked and row.wait_event is not None:
                return row.wait_event


@pytest.mark.parametrize("system_count", [2, 50])
async def test_prompt_seed_and_count_convergence_share_agent_locks(processing_tenant, monkeypatch, system_count):
    """Concurrent startup must wait before touching rows held by prompt seeding."""
    from agentflow_core.agents.sub_agent import SubAgent

    db = await get_database()
    agent_ids = sorted(str(uuid4()) for _ in range(system_count))
    user_agent_id = str(uuid4())
    names = {agent_id: f"bootstrap-lock-{index}" for index, agent_id in enumerate(agent_ids)}
    monkeypatch.setattr(
        "agentflow_core.bootstrap.tenant_bootstrap.AgentFactory.list_implementations",
        lambda: dict.fromkeys(names.values(), SubAgent),
    )
    # Exercise real seed row locks/config persistence with an intentionally empty catalog.
    monkeypatch.setattr("agentflow_core.bootstrap.tenant_bootstrap.build_prompt_block_catalog", lambda **_kwargs: [])
    monkeypatch.setattr(
        "agentflow_core.bootstrap.tenant_bootstrap.default_prompt_block_ids", lambda _catalog, **_kwargs: []
    )
    async with db.async_session_factory() as session:
        session.add_all([Agent(id=agent_id, name=name, is_system_agent=True) for agent_id, name in names.items()])
        session.add(Agent(id=user_agent_id, name="bootstrap-lock-user", is_system_agent=False, sub_agent_count=77))
        await session.flush()
        await session.execute(
            text("INSERT INTO agent_subagents (parent_id, child_id, archived_at) VALUES (:parent, :child, NULL)"),
            {"parent": agent_ids[0], "child": agent_ids[-1]},
        )
        await session.commit()

    first_seeded, release_seed = asyncio.Event(), asyncio.Event()
    seed_pid = None
    count_pid: asyncio.Queue[int] = asyncio.Queue()
    tasks = []
    count_statements = []
    seed_statements = []
    count_task = None
    seed_task = None

    original_seed = PromptStore.seed_agent_prompt_snapshots_in_session

    async def pause_after_first_seed(store, session, seeds):
        nonlocal seed_pid
        result = await original_seed(store, session, seeds)
        if not first_seeded.is_set():
            seed_pid = await session.scalar(text("SELECT pg_backend_pid()"))
            first_seeded.set()
            await release_seed.wait()
        return result

    @asynccontextmanager
    async def count_session():
        async with db.async_session_factory() as session:
            pid = await session.scalar(text("SELECT pg_backend_pid()"))
            assert pid is not None
            await count_pid.put(pid)
            yield session

    def query(_conn, _cursor, statement, _params, _context, _many):
        if asyncio.current_task() is count_task and "pg_backend_pid" not in statement:
            count_statements.append(statement)
        if asyncio.current_task() is seed_task and "pg_backend_pid" not in statement:
            seed_statements.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", query)
    try:
        monkeypatch.setattr(PromptStore, "seed_agent_prompt_snapshots_in_session", pause_after_first_seed)
        seed_task = asyncio.create_task(_sync_prompt_defaults(db, get_current_tenant()))
        tasks.append(seed_task)
        await asyncio.wait_for(first_seeded.wait(), timeout=5)
        count_task = asyncio.create_task(_sync_sub_agent_counts(SimpleNamespace(async_session_factory=count_session)))
        tasks.append(count_task)
        pid = await asyncio.wait_for(count_pid.get(), timeout=5)
        async with db.async_session_factory() as observer:
            waiting = await _wait_until_blocked(observer, pid, seed_pid)
            assert waiting == "advisory", "counts touched agent rows before taking the shared catalog lock"
        release_seed.set()
        seeded, counted = await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
        assert seeded == system_count + 1
        assert len(seed_statements) == 10  # Preflight and locked bulk writes stay flat across 2/50 system agents.
        assert counted == 1  # Only the parent's count changed.
        assert len(count_statements) == 3  # Exact IDs, one ordered lock set, one update, independent of cardinality.
        async with db.async_session_factory() as session:
            result = await session.execute(
                text("SELECT id, sub_agent_count FROM agents WHERE id = ANY(:ids)"),
                {"ids": [*agent_ids, user_agent_id]},
            )
            rows = dict(result.all())
            assert rows == {**{agent_id: int(agent_id == agent_ids[0]) for agent_id in agent_ids}, user_agent_id: 77}
    finally:
        release_seed.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        event.remove(db.engine.sync_engine, "before_cursor_execute", query)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": [*agent_ids, user_agent_id]})
            await session.commit()


@pytest.mark.parametrize("wait_at", ["advisory", "transactionid"])
async def test_prompt_seed_preserves_user_choice_committed_while_waiting(processing_tenant, monkeypatch, wait_at):
    """Neither config nor owned bodies may be read before the writer finishes."""
    db = await get_database()
    agent_id, block_name = str(uuid4()), f"bootstrap_choice_{uuid4().hex}"
    monkeypatch.setattr(
        "agentflow_core.bootstrap.tenant_bootstrap.default_prompt_block_ids", lambda _catalog, **_kwargs: [block_name]
    )
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name="BootstrapChoice", is_system_agent=False))
        await session.flush()
        session.add(PromptConfig(agent_id=agent_id, block_ids=[block_name], configuration_source="system_default"))
        session.add_all(
            [
                PromptBlock(name=block_name, body="Default instructions", owner_agent_id=owner)
                for owner in (None, agent_id)
            ]
        )
        await session.commit()

    pids: asyncio.Queue[int] = asyncio.Queue()
    task = None

    session_count = 0

    @asynccontextmanager
    async def seed_session():
        nonlocal session_count
        session_count += 1
        async with db.async_session_factory() as session:
            if session_count > 1:  # Observe the locking writer after the nonlocking consistent preflight.
                pid = await session.scalar(text("SELECT pg_backend_pid()"))
                assert pid is not None
                await pids.put(pid)
            yield session

    try:
        async with db.async_session_factory() as writer:
            writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
            if wait_at == "advisory":
                await acquire_locks(writer, [agent_lock_key(agent_id)])
            else:
                # Canonical prompt publication takes the parent row lock without the catalog advisory lock.
                await writer.execute(text("SELECT id FROM agents WHERE id = :id FOR UPDATE"), {"id": agent_id})
            seed_db = SimpleNamespace(async_session_factory=seed_session)
            task = asyncio.create_task(_sync_prompt_defaults(seed_db, get_current_tenant()))
            pid = await asyncio.wait_for(pids.get(), timeout=5)
            async with db.async_session_factory() as observer:
                assert await _wait_until_blocked(observer, pid, writer_pid) == wait_at
            await writer.execute(
                text(
                    "UPDATE prompt_configs SET configuration_source = 'tenant_custom', revision = 2 "
                    "WHERE agent_id = :id AND user_id IS NULL"
                ),
                {"id": agent_id},
            )
            await writer.execute(
                text(
                    "UPDATE prompt_blocks SET body = 'User-authored instructions', revision = 2 "
                    "WHERE owner_agent_id = :id AND name = :name"
                ),
                {"id": agent_id, "name": block_name},
            )
            await writer.commit()
        # Required system snapshots may converge; tenant-authored state must stay exact.
        await asyncio.wait_for(task, timeout=5)
        config = await PromptStore(db).get_prompt_config(agent_id, None)
        block = await PromptStore(db).get_prompt_block(block_name, owner_agent_id=agent_id)
        assert config is not None and block is not None
        assert (config.configuration_source, config.block_ids, config.revision) == ("tenant_custom", [block_name], 2)
        assert (block.body, block.revision) == ("User-authored instructions", 2)
    finally:
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            await session.execute(text("DELETE FROM prompt_blocks WHERE name = :name"), {"name": block_name})
            await session.commit()


async def test_prompt_seed_converges_defaults_and_preserves_tenant_composition(processing_tenant):
    """Missing and system-default compositions converge; tenant-authored compositions stay exact."""
    from agentflow_core.prompts.catalog import build_agent_prompt_block_catalog, default_prompt_block_ids

    db = await get_database()
    custom_id, missing_id, stale_id = (str(uuid4()) for _ in range(3))
    async with db.async_session_factory() as session:
        session.add_all(
            [
                Agent(id=agent_id, name=f"bootstrap-seed-{kind}-{agent_id[:8]}", is_system_agent=False)
                for kind, agent_id in (("custom", custom_id), ("missing", missing_id), ("stale", stale_id))
            ]
        )
        await session.flush()
        session.add_all(
            [
                PromptConfig(agent_id=custom_id, block_ids=["communication"], configuration_source="tenant_custom"),
                PromptConfig(agent_id=stale_id, block_ids=["legacy_default"], configuration_source="system_default"),
            ]
        )
        await session.commit()
    expected_defaults = default_prompt_block_ids(
        build_agent_prompt_block_catalog(
            agent_name="bootstrap-seed-expected",
            owner_agent_id=None,
            db_prompt_blocks=[],
            role=ExecutionType.SUB_AGENT.value,
        ),
        agent_name="bootstrap-seed-expected",
    )

    try:
        await _sync_prompt_defaults(db, get_current_tenant())

        configs = {
            agent_id: await PromptStore(db).get_prompt_config(agent_id, None)
            for agent_id in (custom_id, missing_id, stale_id)
        }
        assert all(config is not None for config in configs.values())
        assert (configs[custom_id].configuration_source, configs[custom_id].block_ids) == (
            "tenant_custom",
            ["communication"],
        )
        for agent_id in (missing_id, stale_id):
            assert (configs[agent_id].configuration_source, configs[agent_id].block_ids) == (
                "system_default",
                expected_defaults,
            )
    finally:
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": [custom_id, missing_id, stale_id]}
            )
            await session.commit()


async def test_bulk_resources_are_bounded_unchanged_and_preserve_collisions(processing_tenant):
    db = await get_database()
    skills = [
        build_skill_default(
            id=str(uuid4()), name=f"bulk-skill-{i}", description="Skill", body="Body", files={"guide.md": "Guide"}
        )
        for i in range(300)
    ]
    artifacts = [ArtifactDefault(f"bulk-artifact-{i}", "Artifact", "Body", "Artifact", "book") for i in range(300)]
    statements = []

    def query(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", query)
    try:
        for count in (1, 10, 300):
            statements.clear()
            assert await sync_resource_defaults(db, skills[:count], artifacts[:count], {}) == (
                skills[:count],
                artifacts[:count],
            )
            assert len(statements) == 5 + 3 * math.ceil(count / 256)
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE skills SET available = false WHERE id = :id"), {"id": skills[0].id})
            await session.execute(
                text("UPDATE artifacts SET available = false WHERE id = :id"), {"id": artifacts[0].id}
            )
            session.add(SkillModel(id=uuid4(), name="tenant-collision", description="Tenant", body="Owned"))
            await session.commit()
            before = (
                await session.execute(text("SELECT id, updated_at FROM skills WHERE id = :id"), {"id": skills[0].id})
            ).one()
        collision = build_skill_default(id=str(uuid4()), name="tenant-collision", description="System", body="Replace")
        accepted, _ = await sync_resource_defaults(db, [*skills, collision], artifacts, {})
        assert collision not in accepted
        async with db.async_session_factory() as session:
            assert (
                await session.execute(text("SELECT id, updated_at FROM skills WHERE id = :id"), {"id": skills[0].id})
            ).one() == before
            assert (
                await session.scalar(text("SELECT available FROM skills WHERE id = :id"), {"id": skills[0].id}) is False
            )
            assert (
                await session.scalar(text("SELECT available FROM artifacts WHERE id = :id"), {"id": artifacts[0].id})
                is False
            )
            assert await session.scalar(text("SELECT body FROM skills WHERE name = 'tenant-collision'")) == "Owned"
        skills[0] = replace(skills[0], files={})
        await sync_resource_defaults(db, skills[:1], [], {})
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    text("SELECT count(*) FROM skill_files WHERE skill_id = :id"), {"id": skills[0].id}
                )
                == 0
            )
        doomed = build_skill_default(
            id=str(uuid4()), name="rollback-skill", description="Skill", body="Body", files={"guide.md": "Guide"}
        )

        def fail_files(_conn, _cursor, statement, _params, _context, _many):
            if "INSERT INTO skill_files" in statement:
                raise RuntimeError("Injected support-file failure")

        event.listen(db.engine.sync_engine, "before_cursor_execute", fail_files)
        try:
            with pytest.raises(RuntimeError, match="support-file failure"):
                await sync_resource_defaults(db, [doomed], [], {})
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", fail_files)
        async with db.async_session_factory() as session:
            assert await session.scalar(text("SELECT count(*) FROM skills WHERE id = :id"), {"id": doomed.id}) == 0
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", query)
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM skills WHERE name LIKE 'bulk-skill-%' OR name = 'tenant-collision'")
            )
            await session.execute(text("DELETE FROM artifacts WHERE name LIKE 'bulk-artifact-%'"))
            await session.commit()


async def test_drifted_skill_files_are_repaired_and_only_they_are_sent(processing_tenant):
    """Bundled files total megabytes, so a sync that finds them unchanged must not send their contents again."""
    db = await get_database()
    files = {"kept.md": "Kept body", "edited.md": "Edited body – ünïcode ✓", "deleted.md": "Deleted body"}
    skill = build_skill_default(id=str(uuid4()), name="file-drift", description="Skill", body="Body", files=files)
    sent: list[str] = []

    def record(_conn, _cursor, _statement, params, _context, _many):
        sent.append(repr(params))

    async def synced_files() -> tuple[dict[str, str], set[str]]:
        sent.clear()
        event.listen(db.engine.sync_engine, "before_cursor_execute", record)
        try:
            await sync_resource_defaults(db, [skill], [], {})
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", record)
        async with db.async_session_factory() as session:
            rows = await session.execute(
                text("SELECT path, content FROM skill_files WHERE skill_id = :id"), {"id": skill.id}
            )
            stored = dict(rows.tuples().all())
        return stored, {path for path in files if any(files[path].split(" ")[0] + " body" in values for values in sent)}

    assert await synced_files() == (files, set(files))
    assert await synced_files() == (files, set())
    async with db.async_session_factory() as session:
        for statement in (
            "UPDATE skill_files SET content = 'Drifted' WHERE skill_id = :id AND path = 'edited.md'",
            "DELETE FROM skill_files WHERE skill_id = :id AND path = 'deleted.md'",
            "INSERT INTO skill_files (skill_id, path, content) VALUES (:id, 'extra.md', 'Extra')",
        ):
            await session.execute(text(statement), {"id": skill.id})
        await session.commit()
    assert await synced_files() == (files, {"edited.md", "deleted.md"})


async def test_concurrent_same_name_tenant_create_skips_only_the_colliding_default(processing_tenant):
    db = await get_database()
    accepted_default = build_skill_default(
        id=str(uuid4()), name="race-accepted", description="System", body="Body", files={"guide.md": "Guide"}
    )
    colliding_default = build_skill_default(
        id=str(uuid4()), name="race-collision", description="System", body="Body", files={"guide.md": "Guide"}
    )
    # A tenant POST /skills for the same name is in flight: invisible to the
    # converger's name check, then committed while its insert waits on the index.
    # The factory is only guaranteed to return a context manager (the tenant
    # registry installs a managed one), so enter it instead of using it bare.
    tenant_scope = db.async_session_factory()
    tenant = await tenant_scope.__aenter__()
    await tenant.execute(
        text("INSERT INTO skills (id, name, description, body) VALUES (:id, 'race-collision', 'Tenant', 'Owned')"),
        {"id": str(uuid4())},
    )
    tenant_pid = await tenant.scalar(text("SELECT pg_backend_pid()"))
    converging = asyncio.create_task(sync_resource_defaults(db, [accepted_default, colliding_default], [], {}))

    async def commit_once_converger_waits():
        try:
            await wait_until_blocked(db.async_session_factory, tenant_pid, converging)
            await tenant.commit()
        finally:
            await tenant_scope.__aexit__(None, None, None)

    committer = asyncio.create_task(commit_once_converger_waits())
    try:
        accepted, _ = await converging
        assert accepted == [accepted_default]
        async with db.async_session_factory() as session:
            rows = (
                await session.execute(text("SELECT name, body FROM skills WHERE name LIKE 'race-%' ORDER BY name"))
            ).all()
            assert [tuple(row) for row in rows] == [("race-accepted", "Body"), ("race-collision", "Owned")]
            assert (
                await session.scalar(
                    text("SELECT count(*) FROM skill_files WHERE skill_id = :id"), {"id": accepted_default.id}
                )
                == 1
            )
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        await committer
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM skills WHERE name LIKE 'race-%'"))
            await session.commit()


async def test_bulk_tool_defaults_are_bounded_and_preserve_user_opt_out(
    processing_tenant, monkeypatch, isolate_tool_registry
):
    from types import SimpleNamespace

    db = await get_database()
    agent_id = str(uuid4())
    tools = {f"bulk-tool-{i}": Tool(name=f"bulk-tool-{i}", description="Bulk", func=lambda: None) for i in range(300)}
    monkeypatch.setattr(
        "agentflow_core.tools.discovery.import_tool_modules",
        lambda *_args, **_kwargs: SimpleNamespace(failed_modules={}),
    )
    # Sync the real system tools first, so the measured syncs below see only this test's 300-tool bulk delta.
    isolate_tool_registry()
    system_tools = tool_registry.snapshot()
    monkeypatch.setattr(
        "agentflow_core.extensions.contributions.extension_contribution_registry.agent_tool_defaults", lambda: {}
    )
    await create_tenant_tool_state().sync_system_tools_to_db(db)
    tool_registry.restore(
        CodeToolSnapshot(
            by_name={**system_tools.by_name, **tools},
            by_id={**system_tools.by_id, **{tool.id: tool for tool in tools.values()}},
        )
    )
    monkeypatch.setattr(
        "agentflow_core.extensions.contributions.extension_contribution_registry.agent_tool_defaults",
        lambda: {"MainAgent": frozenset(tools)},
    )
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name="MainAgent", is_system_agent=True))
        await session.commit()
    statements = []

    def query(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", query)
    try:
        state = create_tenant_tool_state()
        assert await state.sync_system_tools_to_db(db) == 600
        # A fixed set of reads and writes (including the real catalog's requirement checks) plus two statements
        # per 256-tool batch of the whole code catalog, however many tools it holds.
        bounded_statements = 8 + 2 * math.ceil((len(system_tools.by_name) + len(tools)) / 256)
        assert len(statements) == bounded_statements
        statements.clear()
        assert await state.sync_system_tools_to_db(db) == 0
        assert len(statements) == bounded_statements
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "UPDATE agent_tools SET archived_at = now(), assignment_source = 'user' WHERE agent_id = :id "
                    "AND tool_id = (SELECT id FROM tools WHERE name = :name)"
                ),
                {"id": agent_id, "name": "bulk-tool-0"},
            )
            await session.commit()
        assert await state.sync_system_tools_to_db(db) == 0
        assert state.active_tool_assignment_count() == 299
        tool_registry.restore(system_tools)
        monkeypatch.setattr(
            "agentflow_core.extensions.contributions.extension_contribution_registry.agent_tool_defaults", lambda: {}
        )
        await state.sync_system_tools_to_db(db)
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    text(
                        "SELECT count(*) FROM tools WHERE name LIKE 'bulk-tool-%' AND available AND archived_at IS NULL"
                    )
                )
                == 0
            )
            assert (
                await session.scalar(text("SELECT count(*) FROM agent_tools WHERE agent_id = :id"), {"id": agent_id})
                == 1
            )
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", query)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            await session.execute(text("DELETE FROM tools WHERE name LIKE 'bulk-tool-%'"))
            await session.commit()


async def test_prompt_snapshot_batch_has_flat_sql_and_preserves_revision_history(processing_tenant):
    """Bootstrap inserts/updates a whole snapshot batch without per-agent reads or no-op writes."""
    db = await get_database()
    agent_ids = [str(uuid4()) for _ in range(50)]
    statements = []

    def query(_conn, _cursor, statement, *_args):
        statements.append(statement)

    async with db.async_session_factory() as session:
        session.add_all(Agent(id=agent_id, name=f"batch-prompt-{agent_id}") for agent_id in agent_ids)
        await session.commit()
    block = {
        "block_id": "batch_role",
        "body": "Original instructions",
        "description": "Batch role",
        "message": "system",
        "type": "static",
        "mode": "cached",
        "scope": "conversation",
        "tags": [],
        "order": 1,
        "ttl": None,
    }
    seeds = [
        {
            "agent_id": agent_id,
            "block_ids": ["batch_role"],
            "snapshot_blocks": [block],
            "actor_user_id": None,
            "configuration_source": "system_default",
        }
        for agent_id in agent_ids
    ]

    async def write(batch):
        statements.clear()
        event.listen(db.engine.sync_engine, "before_cursor_execute", query)
        try:
            async with db.async_session_factory() as session:
                changed = await PromptStore(db).seed_agent_prompt_snapshots_in_session(session, batch)
                await session.commit()
            return changed, len(statements)
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", query)

    try:
        assert await write(seeds[:1]) == (2, 5)
        assert await write(seeds[1:]) == (98, 5)
        assert await write(seeds) == (0, 3)
        revised = [{**seed, "snapshot_blocks": [{**block, "body": "Revised instructions"}]} for seed in seeds]
        # Updated snapshots append immutable definition history in one bulk write.
        assert await write(revised[:1]) == (1, 5)
        assert await write(revised[1:]) == (49, 5)
        async with db.async_session_factory() as session:
            rows = (
                await session.execute(
                    text("SELECT body, revision, previous FROM prompt_blocks WHERE owner_agent_id = ANY(:ids)"),
                    {"ids": agent_ids},
                )
            ).all()
        assert len(rows) == 50
        assert all(
            (row.body, row.revision, row.previous["body"]) == ("Revised instructions", 2, "Original instructions")
            for row in rows
        )
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = ANY(:ids)"), {"ids": agent_ids})
            await session.commit()


async def test_prompt_bootstrap_does_not_lock_unknown_release_agents(processing_tenant):
    """An untouched other-release row cannot stall this release's unrelated snapshot convergence."""
    db = await get_database()
    unknown_id, user_id = str(uuid4()), str(uuid4())
    unknown_name = f"UnknownReleaseAgent-{unknown_id}"
    async with db.async_session_factory() as session, session.begin():
        session.add_all(
            [
                Agent(id=unknown_id, name=unknown_name, is_system_agent=True),
                Agent(id=user_id, name=f"TenantAgent-{user_id}", is_system_agent=False),
            ]
        )
        await session.flush()
        session.add(PromptConfig(agent_id=unknown_id, block_ids=["other_release_policy"], revision=7))
        session.add(PromptBlock(name="other_release_policy", owner_agent_id=unknown_id, body="Other release bytes"))
    try:
        async with db.async_session_factory() as writer:
            await acquire_locks(writer, [agent_lock_key(unknown_id)])
            await writer.execute(text("SELECT id FROM agents WHERE id=:id FOR UPDATE"), {"id": unknown_id})
            async with asyncio.timeout(5):
                changed = await _sync_prompt_defaults(db, get_current_tenant())
            assert writer.in_transaction() and changed > 0
            assert await PromptStore(db).get_prompt_config(user_id, None) is not None
            retained = await PromptStore(db).get_prompt_config(unknown_id, None)
            assert retained.revision == 7 and retained.block_ids == ["other_release_policy"]
            assert (
                await writer.scalar(text("SELECT body FROM prompt_blocks WHERE owner_agent_id=:id"), {"id": unknown_id})
                == "Other release bytes"
            )
            await writer.rollback()
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(text("DELETE FROM agents WHERE id=ANY(:ids)"), {"ids": [unknown_id, user_id]})


async def test_current_known_prompt_snapshots_do_not_block_unrelated_bootstrap(processing_tenant):
    """A publisher holding a current known agent cannot stall no-op or another agent's initial convergence."""
    from agentflow_core.agents.agent_factory import AgentFactory

    db = await get_database()
    tenant = get_current_tenant()
    agent_id = str(uuid4())
    known_name = next(iter(AgentFactory.list_implementations()))
    async with db.async_session_factory() as session, session.begin():
        session.add(Agent(id=agent_id, name=known_name, is_system_agent=True))
    await _sync_prompt_defaults(db, tenant)
    before = await PromptStore(db).get_prompt_config(agent_id, None)
    new_id = str(uuid4())
    statements = []

    def query(_conn, _cursor, statement, *_args):
        statements.append(statement)

    try:
        async with db.async_session_factory() as writer:
            await acquire_locks(writer, [agent_lock_key(agent_id)])
            await writer.execute(text("SELECT id FROM agents WHERE id=:id FOR UPDATE"), {"id": agent_id})
            event.listen(db.engine.sync_engine, "before_cursor_execute", query)
            try:
                async with asyncio.timeout(5):
                    assert await _sync_prompt_defaults(db, tenant) == 0
                assert len(statements) == 2
                assert all("FOR UPDATE" not in statement and "advisory" not in statement for statement in statements)
            finally:
                event.remove(db.engine.sync_engine, "before_cursor_execute", query)
            async with db.async_session_factory() as session, session.begin():
                session.add(Agent(id=new_id, name=f"new-prompt-{new_id}", is_system_agent=False))
            async with asyncio.timeout(5):
                assert await _sync_prompt_defaults(db, tenant) > 0
            assert await PromptStore(db).get_prompt_config(new_id, None) is not None
            assert await PromptStore(db).get_prompt_config(agent_id, None) == before
            await writer.rollback()
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(text("DELETE FROM agents WHERE id=ANY(:ids)"), {"ids": [new_id, agent_id]})
