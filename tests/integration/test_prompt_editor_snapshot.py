"""Prompt Builder must see one publish snapshot and preserve admin target ownership."""

from uuid import uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy import event, text, update

from app.api_errors import ApiError, api_error_handler
from app.endpoints import prompts
from app.endpoints.shared import AgentPromptBlocksUpdateRequest
from framework.agents.agent_factory import AgentFactory
from framework.database.connection import get_database
from framework.database.migration_models import Agent, AgentSubagents, PromptBlock, PromptConfig
import framework.prompts.catalog_projection as catalog_projection
from framework.prompts.db_blocks import (
    PromptBlockRowsLoadError,
    load_db_prompt_blocks,
)
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


def _admin(tenant: str):
    return authenticated_principal_fixture(user_id="editor-user", tenant_name=tenant, token_scopes=("agentflow:admin",))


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
    monkeypatch.setattr(catalog_projection, "load_db_prompt_blocks", forbidden)
    admin = _admin(processing_tenant)
    engine = db.engine.sync_engine
    sql, leases = [], []

    def query(_connection, _cursor, statement, *_args):
        sql.append(statement)

    def checkout(*_args):
        leases.append(1)

    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    try:
        root = await prompts.get_agent_prompt_blocks(ids[0], admin)
        assert len(sql) == 3 and len(leases) == 1
        assert engine.pool.checkedout() == 0
        assert all(statement.lstrip().upper().startswith("SELECT") for statement in sql)
        assert all("system_catalog_state" not in statement for statement in sql)
        assert root.prompt_block_ids == block_names
        assert "other_owner_only" not in {block.id for block in root.blocks}
        sql.clear()
        leases.clear()
        child = await prompts.get_agent_prompt_blocks(ids[1], admin)
        assert child.prompt_block_ids == []
        assert len(sql) == 3 and len(leases) == 1
        assert engine.pool.checkedout() == 0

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
        old = await prompts.get_agent_prompt_blocks(ids[0], admin)
        assert old.revision == 1
        assert {block.body for block in old.blocks if block.id in block_names} == {"Before publish"}
        new = await prompts.get_agent_prompt_blocks(ids[0], admin)
        assert new.revision == 2
        assert {block.body for block in new.blocks if block.id in block_names} == {"After publish"}
        assert new.catalog_revision != old.catalog_revision
        # Missing snapshots and deactivated targets retain visible errors and release the connection.
        async with db.async_session_factory() as writer:
            await writer.execute(text("DELETE FROM prompt_configs WHERE agent_id=:id"), {"id": ids[2]})
            await writer.execute(update(Agent).where(Agent.id == ids[1]).values(is_active=False))
            await writer.commit()
        with pytest.raises(ApiError) as exc:
            await prompts.get_agent_prompt_blocks(ids[2], admin)
        assert exc.value.status_code == 409 and exc.value.body.code == "agent_prompt_snapshot_missing"
        with pytest.raises(ApiError) as exc:
            await prompts.get_agent_prompt_blocks(ids[1], admin)
        assert exc.value.status_code == 404 and exc.value.body.code == "agent_not_found"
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


async def test_editor_rejects_a_malformed_block_row_like_the_legacy_reads(processing_tenant):
    """A row the runtime loader refuses must not be served by the editor."""
    db = await get_database()
    ids, names = await _seed_family(db)
    bad = f"bad_{ids[0][:8]}"
    async with db.async_session_factory() as session:
        # Whitespace-only body passes every CHECK constraint but not the row contract.
        session.add(PromptBlock(name=bad, owner_agent_id=ids[0], body="   "))
        await session.commit()
    try:
        with pytest.raises(PromptBlockRowsLoadError):
            await prompts.get_agent_prompt_blocks(ids[0], _admin(processing_tenant))
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM prompt_blocks WHERE name=:n"), {"n": bad})
            await session.commit()


async def test_editor_save_conflicts_after_another_worker_publishes(processing_tenant):
    """The editor reports the durable catalog revision; the save guard must accept it."""
    db = await get_database()
    ids, names = await _seed_family(db)
    block = f"cached_{ids[0][:8]}"
    async with db.async_session_factory() as session:
        session.add(PromptBlock(name=block, owner_agent_id=ids[0], body="Before publish"))
        await session.execute(update(PromptConfig).where(PromptConfig.agent_id == ids[0]).values(block_ids=[block]))
        await session.commit()
    admin = _admin(processing_tenant)

    async def save(expected_revision, expected_catalog_revision):
        request = AgentPromptBlocksUpdateRequest(
            prompt_block_ids=[block],
            block_mutations=[],
            expected_revision=expected_revision,
            expected_catalog_revision=expected_catalog_revision,
        )
        return await prompts.put_agent_prompt_blocks(ids[0], request, admin)

    # This worker reads the catalog, then another worker publishes without telling it.
    await load_db_prompt_blocks(None, include_unavailable=True)
    stale_revision = prompts.prompt_catalog_revision(await prompts._prompt_catalog(names[0], ids[0]))
    async with db.async_session_factory() as writer:
        await writer.execute(
            update(PromptBlock).where(PromptBlock.name == block).values(body="After publish", revision=2)
        )
        await writer.commit()
    # Catalog reads see the committed publish immediately; no worker-local row cache hides it.
    assert prompts.prompt_catalog_revision(await prompts._prompt_catalog(names[0], ids[0])) != stale_revision

    with pytest.raises(ApiError) as stale:
        await save(1, stale_revision)
    assert stale.value.status_code == 409
    assert stale.value.body.code == "prompt_catalog_revision_conflict"
    assert (await db.get_prompt_config(ids[0], None)).revision == 1

    editor = await prompts.get_agent_prompt_blocks(ids[0], admin)
    assert editor.catalog_revision != stale_revision
    saved = await save(editor.revision, editor.catalog_revision)
    assert saved.catalog_revision == editor.catalog_revision

    with pytest.raises(ApiError) as exc:
        await save(saved.revision, stale_revision)
    assert exc.value.status_code == 409
    assert exc.value.body.code == "prompt_catalog_revision_conflict"
    assert exc.value.body.details == {"catalog_revision": editor.catalog_revision}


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
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(prompts.router, prefix="/api/v1")
    app.dependency_overrides[prompts._require_prompt_admin] = lambda: principal
    route = f"/api/v1/agents/{ids[1] if subagent else ids[0]}/prompt-blocks"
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
            blocks = {block["id"]: block for block in response.json()["blocks"]}
            assert set(block_names) & blocks.keys() == {block_names[1]}
            assert blocks[block_names[1]]["owner_scope"] == refs[1].model_dump()
            rejected = await client.get(route, headers={**headers, "x-agentflow-scope-id": refs[0].scope_id})
            assert rejected.status_code == 403, rejected.text
            assert rejected.json() == {"detail": "Selected HQ is not authorized"}
    finally:
        current_auth_principal.reset(token)
