"""Prompt Builder must see one publish snapshot and preserve admin target ownership."""

from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy import event, text, update

from app.endpoints import prompts
from app.endpoints.shared import PromptConfigurationRequest
from framework.agents.agent_factory import AgentFactory
from framework.database.connection import get_database
from framework.database.migration_models import Agent, AgentSubagents, PromptBlock, PromptConfig
from framework.prompts.db_blocks import (
    PromptBlockRowsLoadError,
    invalidate_db_prompt_block_rows_cache,
    load_db_prompt_blocks,
)
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("size", [1, 50])
async def test_editor_read_is_bounded_and_consistent_across_concurrent_publish(processing_tenant, monkeypatch, size):
    db = await get_database()
    ids = [str(uuid4()) for _ in range(3)]
    names = [f"EditorSnapshot{ids[0][:8]}{i}" for i in range(3)]
    block_names = [f"editor_{ids[0][:8]}_{i}" for i in range(size)]
    async with db.async_session_factory() as session:
        session.add_all([Agent(id=id, name=name, is_system_agent=False) for id, name in zip(ids, names, strict=True)])
        await session.flush()
        session.add_all([PromptConfig(agent_id=id, block_ids=block_names if id == ids[0] else []) for id in ids])
        session.add_all([PromptBlock(name=name, owner_agent_id=ids[0], body="Before publish") for name in block_names])
        session.add(PromptBlock(name="other_owner_only", owner_agent_id=ids[1], body="Private sibling"))
        session.add(AgentSubagents(parent_id=ids[0], child_id=ids[1]))
        await session.commit()

    async def forbidden(*args, **kwargs):
        raise AssertionError("Prompt editor constructed runtime graph or read cached rows")

    monkeypatch.setattr(AgentFactory, "create_from_db", forbidden)
    monkeypatch.setattr(prompts, "get_agent_by_id", forbidden)
    monkeypatch.setattr(prompts, "load_db_prompt_blocks", forbidden)
    engine = db.engine.sync_engine
    sql, leases = [], []

    def query(_connection, _cursor, statement, *_args):
        sql.append(statement)

    def checkout(*_args):
        leases.append(1)

    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    try:
        root = await prompts.get_prompt_editor_state(id=ids[0])
        assert len(sql) == 3 and len(leases) == 1
        assert engine.pool.checkedout() == 0
        assert all(statement.lstrip().upper().startswith("SELECT") for statement in sql)
        assert all("system_catalog_state" not in statement for statement in sql)
        assert root.configuration.block_ids == block_names
        assert root.catalog.catalog_revision == root.configuration.catalog_revision
        assert "other_owner_only" not in root.catalog.block_ids
        sql.clear()
        leases.clear()
        child = await prompts.get_subagent_prompt_editor_state(id=ids[0], subagent_id=ids[1])
        assert child.configuration.agent_name == names[1]
        assert len(sql) == 5 and len(leases) == 1
        assert engine.pool.checkedout() == 0
        # Parentless non-main agents remain editable; another parent's child does not.
        await prompts.get_subagent_prompt_editor_state(id=ids[0], subagent_id=ids[2])
        with pytest.raises(HTTPException) as exc:
            await prompts.get_subagent_prompt_editor_state(id=ids[2], subagent_id=ids[1])
        assert exc.value.status_code == 404

        original = db.get_prompt_config
        published = False

        async def publish_between_reads(agent_id, user_id, *, session=None):
            nonlocal published
            row = await original(agent_id, user_id, session=session)
            if not published:
                async with db.async_session_factory() as writer:
                    await writer.execute(update(PromptConfig).where(PromptConfig.agent_id == ids[0]).values(revision=2))
                    await writer.execute(
                        update(PromptBlock)
                        .where(PromptBlock.owner_agent_id == ids[0])
                        .values(body="After publish", revision=2)
                    )
                    await writer.commit()
                published = True
            return row

        monkeypatch.setattr(db, "get_prompt_config", publish_between_reads)
        old = await prompts.get_prompt_editor_state(id=ids[0])
        assert old.configuration.revision == 1
        assert {block.body for block in old.catalog.blocks if block.id in block_names} == {"Before publish"}
        new = await prompts.get_prompt_editor_state(id=ids[0])
        assert new.configuration.revision == 2
        assert {block.body for block in new.catalog.blocks if block.id in block_names} == {"After publish"}
        assert new.catalog.catalog_revision != old.catalog.catalog_revision
        assert new.catalog.catalog_revision == new.configuration.catalog_revision
        # Missing snapshots and deactivated targets retain visible errors and release the connection.
        async with db.async_session_factory() as writer:
            await writer.execute(text("DELETE FROM prompt_configs WHERE agent_id=:id"), {"id": ids[2]})
            await writer.execute(update(Agent).where(Agent.id == ids[1]).values(is_active=False))
            await writer.commit()
        with pytest.raises(HTTPException) as exc:
            await prompts.get_prompt_editor_state(id=ids[2])
        assert exc.value.status_code == 409 and exc.value.detail["code"] == "agent_prompt_snapshot_missing"
        with pytest.raises(HTTPException) as exc:
            await prompts.get_subagent_prompt_editor_state(id=ids[0], subagent_id=ids[1])
        assert exc.value.status_code == 404
        assert engine.pool.checkedout() == 0
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)


async def _seed_family(db):
    """Parent with one assigned child, plus another parent's child; returns ids and names."""
    ids = [str(uuid4()) for _ in range(4)]
    names = [f"EditorFamily{ids[0][:8]}{i}" for i in range(4)]
    async with db.async_session_factory() as session:
        session.add_all([Agent(id=id, name=name, is_system_agent=False) for id, name in zip(ids, names, strict=True)])
        await session.flush()
        session.add_all([PromptConfig(agent_id=id, block_ids=[]) for id in ids])
        session.add(AgentSubagents(parent_id=ids[0], child_id=ids[1]))
        session.add(AgentSubagents(parent_id=ids[2], child_id=ids[3]))
        await session.commit()
    return ids, names


async def test_subagent_prompt_reads_resolve_an_assigned_child_by_name(processing_tenant, monkeypatch):
    """The sub-agent GET routes accept a child's name like the write routes on the same prefix."""
    db = await get_database()
    ids, names = await _seed_family(db)

    async def forbidden(*args, **kwargs):
        raise AssertionError("Sub-agent prompt read constructed a runtime graph")

    monkeypatch.setattr(AgentFactory, "create_from_db", forbidden)
    monkeypatch.setattr(prompts, "get_agent_by_id", forbidden)

    by_id = await prompts.get_subagent_prompt_blocks(id=ids[0], subagent_id=ids[1], _current_user=None)
    by_name = await prompts.get_subagent_prompt_blocks(id=ids[0], subagent_id=names[1], _current_user=None)
    assert by_name == by_id
    config = await prompts.get_subagent_prompt_configuration(id=ids[0], subagent_id=names[1], current_user=None)
    assert config.agent_name == names[1]
    editor = await prompts.get_subagent_prompt_editor_state(id=ids[0], subagent_id=names[1])
    assert editor.configuration.agent_name == names[1]

    principal = authenticated_principal_fixture(
        user_id="prompt-editor", tenant_name=processing_tenant, token_scopes=("agentflow:admin",)
    )
    saved = await prompts.save_subagent_prompt_configuration(
        id=ids[0],
        subagent_id=names[1],
        request=PromptConfigurationRequest(
            block_ids=[],
            expected_revision=config.revision,
            expected_catalog_revision=editor.catalog.catalog_revision,
        ),
        current_user=principal,
    )
    assert saved.agent_name == names[1] and saved.revision == config.revision + 1
    durable = await prompts.get_subagent_prompt_configuration(id=ids[0], subagent_id=ids[1], current_user=principal)
    assert durable.revision == saved.revision and durable.block_ids == []

    # A name resolves only among this parent's active children; misses keep the legacy 404.
    for parent_id, lookup in ((ids[0], names[3]), (ids[0], ids[3]), (ids[0], "nope"), (ids[0], names[1].lower())):
        with pytest.raises(HTTPException) as exc:
            await prompts.get_subagent_prompt_blocks(id=parent_id, subagent_id=lookup, _current_user=None)
        assert exc.value.status_code == 404
        assert exc.value.detail == f"Sub-agent '{lookup}' not found"
    async with db.async_session_factory() as writer:
        await writer.execute(update(Agent).where(Agent.id == ids[1]).values(is_active=False))
        await writer.commit()
    with pytest.raises(HTTPException) as exc:
        await prompts.get_subagent_prompt_blocks(id=ids[0], subagent_id=names[1], _current_user=None)
    assert exc.value.status_code == 404
    assert db.engine.sync_engine.pool.checkedout() == 0


async def test_editor_rejects_a_malformed_block_row_like_the_legacy_reads(processing_tenant):
    """A row the cached loader refuses must not be served by the editor."""
    db = await get_database()
    ids, names = await _seed_family(db)
    bad = f"bad_{ids[0][:8]}"
    async with db.async_session_factory() as session:
        # Whitespace-only body passes every CHECK constraint but not the row contract.
        session.add(PromptBlock(name=bad, owner_agent_id=ids[0], body="   "))
        await session.commit()
    await invalidate_db_prompt_block_rows_cache(processing_tenant)
    try:
        with pytest.raises(PromptBlockRowsLoadError):
            await prompts.get_prompt_blocks(id=ids[0])
        with pytest.raises(PromptBlockRowsLoadError):
            await prompts.get_prompt_editor_state(id=ids[0])
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM prompt_blocks WHERE name=:n"), {"n": bad})
            await session.commit()
        await invalidate_db_prompt_block_rows_cache(processing_tenant)


async def test_editor_revision_saves_on_a_worker_whose_row_cache_missed_a_publish(processing_tenant):
    """The editor reports the durable catalog revision; the save guard must accept it."""
    db = await get_database()
    ids, names = await _seed_family(db)
    block = f"cached_{ids[0][:8]}"
    async with db.async_session_factory() as session:
        session.add(PromptBlock(name=block, owner_agent_id=ids[0], body="Before publish"))
        await session.execute(update(PromptConfig).where(PromptConfig.agent_id == ids[0]).values(block_ids=[block]))
        await session.commit()
    user = SimpleNamespace(user_id="editor-user", tenant_name=processing_tenant, principal_type="user")

    async def save(expected_revision, expected_catalog_revision):
        request = PromptConfigurationRequest(
            block_ids=[block],
            block_mutations=[],
            expected_revision=expected_revision,
            expected_catalog_revision=expected_catalog_revision,
        )
        return await prompts._save_and_persist(ids[0], names[0], request, user)

    await invalidate_db_prompt_block_rows_cache(processing_tenant)
    try:
        # This worker's row cache is warm, then another worker publishes without telling it.
        await load_db_prompt_blocks(None, include_disabled=True)
        stale_revision = prompts.prompt_catalog_revision(await prompts._prompt_catalog(names[0], ids[0]))
        async with db.async_session_factory() as writer:
            await writer.execute(
                update(PromptBlock).where(PromptBlock.name == block).values(body="After publish", revision=2)
            )
            await writer.commit()
        assert prompts.prompt_catalog_revision(await prompts._prompt_catalog(names[0], ids[0])) == stale_revision

        # An old revision must fail even when it still matches this worker's stale cache.
        with pytest.raises(HTTPException) as stale:
            await save(1, stale_revision)
        assert stale.value.status_code == 409
        assert stale.value.detail["code"] == "prompt_catalog_revision_conflict"
        assert (await db.get_prompt_config(ids[0], None)).revision == 1

        editor = await prompts.get_prompt_editor_state(id=ids[0])
        assert editor.catalog.catalog_revision != stale_revision
        saved = await save(editor.configuration.revision, editor.catalog.catalog_revision)
        assert saved.catalog_revision == editor.catalog.catalog_revision

        # A revision that matches neither the cache nor the durable rows is still a conflict.
        with pytest.raises(HTTPException) as exc:
            await save(saved.revision, stale_revision)
        assert exc.value.status_code == 409
        assert exc.value.detail["code"] == "prompt_catalog_revision_conflict"
        assert exc.value.detail["catalog_revision"] == editor.catalog.catalog_revision
    finally:
        await invalidate_db_prompt_block_rows_cache(processing_tenant)


@pytest.mark.parametrize("subagent", [False, True])
async def test_editor_applies_verified_selected_scope_before_projecting_blocks(
    processing_tenant, monkeypatch, subagent
):
    """Editor responses follow the selected HQ, not the principal's previous HQ."""
    from fastapi import FastAPI, Request
    from httpx import ASGITransport, AsyncClient

    from app.endpoints import prompt_block_scope
    from framework.context.tool_context import current_auth_principal
    from framework.plugins.contracts import ScopeOption, ScopePath, ScopeRef

    db = await get_database()
    ids, _ = await _seed_family(db)
    refs = [ScopeRef(provider="test", scope_type="hq", scope_id=f"hq-{uuid4()}") for _ in range(2)]
    block_names = [f"scope_{uuid4().hex}" for _ in refs]
    async with db.async_session_factory() as session:
        session.add_all(
            [
                PromptBlock(name=name, body=f"Private instructions for {ref.scope_id}", owner_scope=ref.model_dump())
                for name, ref in zip(block_names, refs, strict=True)
            ]
        )
        await session.commit()
    principal = authenticated_principal_fixture(
        user_id="scoped-editor", tenant_name=processing_tenant, token_scopes=("agentflow:admin",)
    ).model_copy(update={"runtime_scope_path": ({"provider": "test", "scopeType": "hq", "scopeId": refs[0].scope_id},)})

    async def verified_selection(request: Request, _principal, *, scope_label):
        assert scope_label == "Prompt blocks"
        if request.headers["x-agentflow-scope-id"] != refs[1].scope_id:
            raise HTTPException(status_code=403, detail="Selected HQ is not authorized")
        return "test", ScopePath(segments=(ScopeOption(ref=refs[1], display_name="Selected HQ"),))

    monkeypatch.setattr(prompt_block_scope, "resolve_verified_scope_selection", verified_selection)
    app = FastAPI()
    app.include_router(prompts.router, prefix="/api/v1")
    app.dependency_overrides[prompts._require_prompt_admin] = lambda: principal
    route = f"/api/v1/agent/{ids[0]}"
    if subagent:
        route += f"/subagents/{ids[1]}"
    route += "/prompts/editor"
    headers = {
        "x-agentflow-scope-provider": "test",
        "x-agentflow-scope-type": "hq",
        "x-agentflow-scope-id": refs[1].scope_id,
    }
    token = current_auth_principal.set(principal)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(route, headers=headers)
            assert response.status_code == 200, response.text
            blocks = {block["id"]: block for block in response.json()["catalog"]["blocks"]}
            assert set(block_names) & blocks.keys() == {block_names[1]}
            assert blocks[block_names[1]]["owner_scope"] == refs[1].model_dump()
            rejected = await client.get(route, headers={**headers, "x-agentflow-scope-id": refs[0].scope_id})
            assert rejected.status_code == 403, rejected.text
            assert rejected.json() == {"detail": "Selected HQ is not authorized"}
    finally:
        current_auth_principal.reset(token)
