"""Prompt history retains authored text without restoring live targets or losing atomic audit guarantees."""

import asyncio
import json
from uuid import UUID, uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import event, select, text

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import catalog_origins, prompt_block_versions as versions, prompt_blocks as blocks
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import AdminAuditEvent, PromptBlockDefinitionVersion
from agentflow_core.database.prompt_store import PromptStore
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
async def prompt_history_api(processing_tenant):
    db = await get_database()
    await bootstrap_tenant(db)
    owner = authenticated_principal_fixture(
        user_id=canonical_test_user_id("prompt-history-owner"),
        tenant_name=processing_tenant,
        token_scopes=("agentflow:admin",),
    )
    actor = [owner]
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(blocks.router, prefix="/api/v1")
    app.include_router(versions.router, prefix="/api/v1")
    app.include_router(catalog_origins.router, prefix="/api/v1")
    app.dependency_overrides[blocks.get_current_principal] = lambda: actor[0]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, owner, actor


async def create(client):
    name = "history_" + uuid4().hex[:12]
    response = await client.post(
        "/api/v1/prompt-blocks", json={"name": name, "description": "Original", "body": "Original private instruction."}
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_prompt_restore_retains_current_targets_and_audits_exact_source_without_text(prompt_history_api):
    client, owner, actor = prompt_history_api
    created = await create(client)
    path = "/api/v1/prompt-blocks/" + created["id"]
    changed = await client.patch(
        path,
        json={
            "expected_revision": 1,
            "body": "Changed private instruction.",
            "agents": ["MainAgent"],
            "available": False,
        },
    )
    assert changed.status_code == 200, changed.text
    previous = await client.get(path + "/versions/1")
    assert previous.status_code == 200, previous.text
    assert previous.json()["definition"]["body"] == created["body"]
    assert set(previous.json()["definition"]).isdisjoint({"available", "agents", "owner_agent_id", "owner_scope"})
    compared = await client.get(path + "/versions/1/comparison")
    assert compared.status_code == 200, compared.text
    assert [c["field"] for c in compared.json()["changes"]] == ["body"]
    stale = await client.post(path + "/versions/1/restore", json={"expected_revision": 1})
    assert (stale.status_code, stale.json()["code"]) == (409, "prompt_block_revision_conflict")
    restored = await client.post(path + "/versions/1/restore", json={"expected_revision": 2})
    assert restored.status_code == 200, restored.text
    assert (
        restored.json()["revision"],
        restored.json()["body"],
        restored.json()["agents"],
        restored.json()["available"],
    ) == (3, created["body"], ["MainAgent"], False)
    history = await client.get(path + "/versions?limit=1")
    assert [v["revision"] for v in history.json()] == [2]
    assert [v["revision"] for v in (await client.get(path + "/versions?before_revision=2")).json()] == [1]
    db = await get_database()
    async with db.async_session_factory() as session:
        audit = await session.scalar(
            select(AdminAuditEvent).where(
                AdminAuditEvent.resource_id == created["id"], AdminAuditEvent.action == "prompt_block.restore"
            )
        )
        assert audit.after["restored_from_revision"] == 1
        assert audit.after["revision"] == 3
        assert created["body"] not in json.dumps({"before": audit.before, "after": audit.after})
    policy = await client.patch(path, json={"expected_revision": 3, "agents": [], "available": True})
    assert policy.status_code == 200, policy.text
    legacy_revert = await client.post(path + "/revert", params={"expected_revision": 4})
    assert legacy_revert.status_code == 200, legacy_revert.text
    assert (legacy_revert.json()["revision"], legacy_revert.json()["agents"], legacy_revert.json()["available"]) == (
        5,
        ["MainAgent"],
        False,
    )
    actor[0] = authenticated_principal_fixture(
        user_id=canonical_test_user_id("prompt-history-member"), tenant_name=owner.tenant_name, token_scopes=()
    )
    assert (await client.get(path + "/versions/1")).status_code == 403


async def test_prompt_edit_and_restore_roll_back_on_audit_failure_and_fence_concurrent_retries(prompt_history_api):
    client, _owner, _actor = prompt_history_api
    created = await create(client)
    path = "/api/v1/prompt-blocks/" + created["id"]
    db = await get_database()

    def reject_audit(_conn, _cursor, sql, *_args):
        if "INSERT INTO admin_audit_events" in sql:
            raise RuntimeError("isolated audit unavailable")

    event.listen(db.engine.sync_engine, "before_cursor_execute", reject_audit)
    try:
        with pytest.raises(RuntimeError, match="isolated audit unavailable"):
            await client.patch(path, json={"expected_revision": 1, "body": "Must roll back"})
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", reject_audit)
    current = await PromptStore(db).get_prompt_block(created["id"])
    assert (current.revision, current.body) == (1, created["body"])
    async with db.async_session_factory() as session:
        assert (
            await session.scalars(
                select(PromptBlockDefinitionVersion).where(
                    PromptBlockDefinitionVersion.prompt_block_id == UUID(current.id)
                )
            )
        ).all() == []
    changed = await client.patch(path, json={"expected_revision": 1, "body": "Second"})
    assert changed.status_code == 200, changed.text
    result = await asyncio.gather(
        *(client.post(path + "/versions/1/restore", json={"expected_revision": 2}) for _ in range(2))
    )
    assert sorted(r.status_code for r in result) == [200, 409]
    assert (await PromptStore(db).get_prompt_block(created["id"])).revision == 3


async def test_prompt_first_history_write_retains_real_previous_revision_without_inventing_older_source(
    prompt_history_api,
):
    client, _owner, _actor = prompt_history_api
    created = await create(client)
    path = "/api/v1/prompt-blocks/" + created["id"]
    db = await get_database()
    row = await PromptStore(db).get_prompt_block(created["id"])
    old = row.model_dump(
        include={
            "description",
            "message",
            "type",
            "mode",
            "scope",
            "tags",
            "order",
            "ttl",
            "agents",
            "body",
            "available",
        }
    )
    # A real pre-history row retains exactly one older source; revisions before that are unknown.
    async with db.async_session_factory() as session:
        await session.execute(
            text(
                "UPDATE prompt_blocks SET revision=5, body='Fifth', previous=CAST(:previous AS jsonb) "
                "WHERE id=CAST(:id AS uuid)"
            ),
            {"id": row.id, "previous": json.dumps(old)},
        )
        await session.commit()
    changed = await client.patch(path, json={"expected_revision": 5, "body": "Sixth"})
    assert changed.status_code == 200, changed.text
    assert [v["revision"] for v in (await client.get(path + "/versions")).json()] == [5, 4]
    retained = await client.get(path + "/versions/4")
    assert retained.status_code == 200, retained.text
    assert retained.json()["definition"]["body"] == created["body"]
    assert (await client.get(path + "/versions/3")).status_code == 404
    seventh = await client.patch(path, json={"expected_revision": 6, "body": "Seventh"})
    assert seventh.status_code == 200, seventh.text
    assert [v["revision"] for v in (await client.get(path + "/versions")).json()] == [6, 5, 4]


async def test_owned_prompt_snapshot_history_is_batched_and_restore_preserves_composition(prompt_history_api):
    from agentflow_core.models.agent_models import AgentConfig

    client, owner, _actor = prompt_history_api
    db = await get_database()
    counts = {}
    for size in (1, 8):
        agent_id = str(uuid4())
        await AgentCatalogStore(db).create_agent(
            AgentConfig(id=agent_id, name="HistoryAgent" + uuid4().hex, is_system_agent=False)
        )
        snapshots = [
            {
                "block_id": "owned_" + uuid4().hex[:12],
                "description": "Owned",
                "message": "system",
                "type": "static",
                "mode": "cached",
                "scope": "conversation",
                "tags": [],
                "order": 1,
                "ttl": None,
                "body": "Original owned instruction",
            }
            for _ in range(size)
        ]
        seed = {
            "agent_id": agent_id,
            "block_ids": [b["block_id"] for b in snapshots],
            "snapshot_blocks": snapshots,
            "actor_user_id": owner.user_id,
            "configuration_source": "system_default",
        }
        async with db.async_session_factory() as session:
            await PromptStore(db).seed_agent_prompt_snapshots_in_session(session, [seed])
            await session.commit()
        changed = [{**b, "body": "Changed owned instruction"} for b in snapshots]
        statements = []

        def count(_conn, _cursor, sql, *_args, _statements=statements):
            _statements.append(sql)

        event.listen(db.engine.sync_engine, "before_cursor_execute", count)
        try:
            async with db.async_session_factory() as session:
                await PromptStore(db).seed_agent_prompt_snapshots_in_session(
                    session, [{**seed, "snapshot_blocks": changed}]
                )
                await session.commit()
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", count)
        counts[size] = len(statements)
        block_name = snapshots[0]["block_id"]
        path = f"/api/v1/prompt-blocks/{block_name}/versions/1"
        assert (await client.get(path)).status_code == 404
        old = await client.get(path, params={"owner_agent_id": agent_id})
        assert old.status_code == 200, old.text
        assert old.json()["definition"]["body"] == snapshots[0]["body"]
        before = await PromptStore(db).get_prompt_config(agent_id, None)
        restored = await client.post(
            path + "/restore", params={"owner_agent_id": agent_id}, json={"expected_revision": 2}
        )
        assert restored.status_code == 200, restored.text
        assert restored.json()["body"] == snapshots[0]["body"]
        current = await PromptStore(db).get_prompt_block(block_name, owner_agent_id=agent_id)
        assert (current.owner_agent_id, current.revision) == (agent_id, 3)
        after = await PromptStore(db).get_prompt_config(agent_id, None)
        assert (after.block_ids, after.revision) == (before.block_ids, before.revision)
        published = await PromptStore(db).publish_tenant_prompt_config(
            agent_id=agent_id,
            agent_name="HistoryAgent",
            block_ids=after.block_ids,
            actor_user_id=owner.user_id,
            expected_revision=after.revision,
            block_mutations=[
                {
                    **snapshots[0],
                    "action": "update",
                    "expected_revision": 3,
                    "body": "Published instruction",
                    "available": True,
                }
            ],
            db_backed_block_ids=after.block_ids,
        )
        retained = await client.get(
            f"/api/v1/prompt-blocks/{block_name}/versions/3", params={"owner_agent_id": agent_id}
        )
        assert retained.status_code == 200, retained.text
        assert retained.json()["definition"]["body"] == snapshots[0]["body"]
        await PromptStore(db).publish_tenant_prompt_config(
            agent_id=agent_id,
            agent_name="HistoryAgent",
            block_ids=[name for name in after.block_ids if name != block_name],
            actor_user_id=owner.user_id,
            expected_revision=published.revision,
            block_mutations=[{"action": "reset", "block_id": block_name, "expected_revision": 4}],
            db_backed_block_ids=[name for name in after.block_ids if name != block_name],
        )
        async with db.async_session_factory() as session:
            document = await session.scalar(
                select(PromptBlockDefinitionVersion.document).where(
                    PromptBlockDefinitionVersion.prompt_block_id == UUID(current.id),
                    PromptBlockDefinitionVersion.revision == 4,
                )
            )
            assert document["definition"]["body"] == "Published instruction"
    assert counts[1] == counts[8], counts


async def test_prompt_create_and_delete_join_content_free_audit_and_roll_back_on_failure(
    _legacy_lifecycle_database, prompt_history_api
):
    import hashlib

    from agentflow_core.database.migration_models import PromptBlock

    client, owner, _actor = prompt_history_api
    db = await get_database()
    name = "audit_" + uuid4().hex[:12]
    private_body = "Private authored instruction " + uuid4().hex
    path = "/api/v1/prompt-blocks/" + name

    def reject_audit(_conn, _cursor, sql, *_args):
        if "INSERT INTO admin_audit_events" in sql:
            raise RuntimeError("isolated audit unavailable")

    event.listen(db.engine.sync_engine, "before_cursor_execute", reject_audit)
    try:
        with pytest.raises(RuntimeError, match="isolated audit unavailable"):
            await client.post("/api/v1/prompt-blocks", json={"name": name, "body": private_body})
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", reject_audit)
    assert await PromptStore(db).get_prompt_block(name) is None
    async with db.async_session_factory() as session:
        assert (await session.scalars(select(AdminAuditEvent).where(AdminAuditEvent.resource_id == name))).all() == []
        assert (
            await session.scalar(
                text("SELECT count(*) FROM catalog_origin_receipts WHERE resource_id=:name"), {"name": name}
            )
            == 0
        )
    created = await client.post("/api/v1/prompt-blocks", json={"name": name, "body": private_body})
    assert created.status_code == 201, created.text
    origin_path = f"/api/v1/catalog/prompt_block/{name}/origin"
    origin = await client.get(origin_path)
    assert origin.status_code == 200, origin.text
    assert origin.json()["surface"] == "catalog_api" and origin.json()["model_name"] is None
    assert origin.json()["conversation_id"] is None and origin.json()["can_open_conversation"] is False
    assert private_body not in origin.text
    _actor[0] = owner.model_copy(update={"token_scopes": []})
    assert (await client.get(origin_path)).status_code == 403
    _actor[0] = owner
    main = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    async with db.async_session_factory() as sql, sql.begin():
        sql.add(
            PromptBlock(name=name, owner_agent_id=main.id, body="Private shadow must not inherit shared provenance")
        )
    shadow = await client.get(origin_path, params={"owner_agent_id": main.id})
    assert shadow.status_code == 404 and shadow.json()["code"] == "catalog_origin_not_recorded"
    async with db.async_session_factory() as sql, sql.begin():
        await sql.execute(
            text(
                "UPDATE prompt_blocks SET owner_scope=CAST(:scope AS jsonb) WHERE name=:name AND owner_agent_id IS NULL"
            ),
            {"name": name, "scope": json.dumps({"provider": "fixture", "scope_type": "group", "scope_id": "private"})},
        )
    denied = await client.get(origin_path)
    assert denied.status_code == 404 and denied.json()["code"] == "catalog_resource_not_found"
    async with db.async_session_factory() as sql, sql.begin():
        await sql.execute(
            text("UPDATE prompt_blocks SET owner_scope=NULL WHERE name=:name AND owner_agent_id IS NULL"),
            {"name": name},
        )
    before = await PromptStore(db).get_prompt_block(name)
    before_hash = hashlib.sha256(
        json.dumps(before.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()
    event.listen(db.engine.sync_engine, "before_cursor_execute", reject_audit)
    try:
        with pytest.raises(RuntimeError, match="isolated audit unavailable"):
            await client.delete(path, params={"expected_revision": 1})
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", reject_audit)
    retained = await PromptStore(db).get_prompt_block(name)
    assert retained is not None, "Audit failure must leave the prompt block active"
    assert (retained.id, retained.revision, retained.body, retained.available) == (
        before.id,
        1,
        private_body,
        True,
    )
    async with db.async_session_factory() as session:
        assert list(
            await session.scalars(select(AdminAuditEvent.action).where(AdminAuditEvent.resource_id == name))
        ) == ["prompt_block.create"]
    deleted = await client.delete(path, params={"expected_revision": 1})
    assert deleted.status_code == 204, deleted.text
    assert await PromptStore(db).get_prompt_block(name) is None
    assert (await client.get(origin_path)).status_code == 404
    async with db.async_session_factory() as session:
        stored, active = (
            await session.execute(
                select(PromptBlock, text("is_active")).where(
                    PromptBlock.name == name, PromptBlock.owner_agent_id.is_(None)
                )
            )
        ).one()
        assert stored.body == private_body and stored.archived_at is not None and active is False
        audits = list(
            await session.scalars(
                select(AdminAuditEvent).where(AdminAuditEvent.resource_id == name).order_by(AdminAuditEvent.created_at)
            )
        )
        assert [row.action for row in audits] == ["prompt_block.create", "prompt_block.delete"]
        assert {(row.tenant_name, row.actor_user_id) for row in audits} == {(owner.tenant_name, owner.user_id)}
        assert audits[0].before is None and audits[1].after is None
        assert audits[1].before == {"name": name, "available": True, "revision": 1, "definition_sha256": before_hash}
        assert private_body not in json.dumps([(row.before, row.after) for row in audits])
        assert (
            await session.scalar(
                text("SELECT count(*) FROM catalog_origin_receipts WHERE resource_id=:name"), {"name": name}
            )
            == 1
        )
