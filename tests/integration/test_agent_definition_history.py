"""Agent settings restore keeps current grants, policy, and prompt composition authoritative."""

import asyncio
import importlib
import json
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import event, select, text

from agentflow_core.agent_catalog.shared_registry import set_agent_registry
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import agent_versions as versions, agents, catalog_origins
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.database.agent_definition_history import AGENT_PRESENTATION_FIELDS
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import AdminAuditEvent, AgentDefinitionVersion
from agentflow_core.database.prompt_store import PromptStore
from agentflow_core.tools.tool_service import ToolService
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.prepared_catalog("OPENAI_API_KEY")]


@pytest.fixture
async def history_api(processing_tenant):
    # Modules without a prepared catalog import this fixture, so it bootstraps its own.
    await bootstrap_tenant(await get_database())
    set_agent_registry(DatabaseBackedRegistry(cache_enabled=False))
    owner = authenticated_principal_fixture(
        user_id=canonical_test_user_id("agent-history-owner"),
        tenant_name=processing_tenant,
        token_scopes=("agentflow:admin",),
    )
    actor = [owner]
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(agents.router, prefix="/api/v1")
    app.include_router(versions.router, prefix="/api/v1")
    app.include_router(catalog_origins.router, prefix="/api/v1")
    app.dependency_overrides[agents.get_current_user] = lambda: actor[0]
    app.dependency_overrides[get_current_principal] = lambda: actor[0]
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, owner, actor
    finally:
        set_agent_registry(None)


async def create(client, **fields):
    response = await client.post(
        "/api/v1/agents",
        json={
            "name": "HistoryAgent" + uuid4().hex[:12],
            "description": "Original guidance",
            "tool_ids": [],
            "skill_ids": [],
            "artifact_type_ids": [],
            "knowledge_base_ids": [],
            "mention_type_ids": [],
            **fields,
        },
    )
    assert response.status_code == 201, response.text
    assert response.json()["revision"] == 1
    return response.json()


async def test_agent_restore_replaces_settings_but_preserves_live_policy_and_prompt_composition(history_api):
    client, owner, actor = history_api
    tool = await ToolService.create_tool(
        is_public=True,
        user_id=owner.user_id,
        name="history_choice_" + uuid4().hex[:12],
        description="Retained user choice",
        function_code="export function choice() { return 0; }",
        auth="service",
        sandbox_mode="sugarbun",
        export_name="choice",
        param_names=[],
        args_schema={"type": "object", "properties": {}, "additionalProperties": False},
    )
    created = await create(client, tool_ids=[tool.id])
    db = await get_database()
    path = "/api/v1/agents/" + created["id"]
    async with db.async_session_factory() as session:
        await session.execute(
            text(
                "UPDATE agents SET extra_metadata=COALESCE(extra_metadata,'{}'::jsonb) "
                "|| CAST(:policy AS jsonb) WHERE id=:id"
            ),
            {
                "id": created["id"],
                "policy": json.dumps(
                    {
                        "require_approval": True,
                        "locked_arguments": {"reasoning_effort": "low"},
                        "private_runtime_token": "host-only-secret",
                    }
                ),
            },
        )
        await session.commit()
        before_tools = (
            await session.execute(
                text(
                    "SELECT tool_id::text, config, (archived_at IS NULL) AS is_active, assignment_source FROM "
                    "agent_tools WHERE agent_id=:id ORDER BY tool_id"
                ),
                {"id": created["id"]},
            )
        ).all()
    before_prompt = await PromptStore(db).get_prompt_config(created["id"], None)
    before = await AgentDefinitionStore(db).get_agent(created["id"])
    changed = await client.patch(
        path,
        json={
            "expected_revision": 1,
            "description": "Changed guidance",
            "available": False,
            "max_turns": 12,
            "icon": "sparkles",
            "additional_context": {"private_note": "Authored context"},
            "llm_config": {"max_tokens": 800},
        },
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["revision"] == 2
    previous = await client.get(path + "/versions/1")
    assert previous.status_code == 200, previous.text
    assert previous.json()["definition"]["description"] == "Original guidance"
    assert set(previous.json()["definition"]).isdisjoint(
        {
            "available",
            "require_approval",
            "locked_arguments",
            "metadata",
            "prompt_block_ids",
            "tool_ids",
            "knowledge_base_ids",
        }
    )
    assert "host-only-secret" not in previous.text
    compared = await client.get(path + "/versions/1/comparison")
    assert compared.status_code == 200
    assert {c["field"] for c in compared.json()["changes"]} == {
        "description",
        "max_turns",
        "icon",
        "additional_context",
        "llm_config",
    }
    stale = await client.post(path + "/versions/1/restore", json={"expected_revision": 1})
    assert (stale.status_code, stale.json()["code"]) == (409, "agent_revision_conflict")
    restored = await client.post(path + "/versions/1/restore", json={"expected_revision": 2})
    assert restored.status_code == 200, restored.text
    final = restored.json()
    assert (
        final["revision"],
        final["description"],
        final["icon"],
        final["additional_context"],
        final["llm_config"],
        final["available"],
    ) == (3, "Original guidance", created["icon"], None, {}, False)
    current = await AgentDefinitionStore(db).get_agent(created["id"])
    assert {key: value for key, value in current.metadata.items() if key not in AGENT_PRESENTATION_FIELDS} == {
        key: value for key, value in before.metadata.items() if key not in AGENT_PRESENTATION_FIELDS
    }
    prompt = await PromptStore(db).get_prompt_config(created["id"], None)
    assert (prompt.block_ids, prompt.revision) == (before_prompt.block_ids, before_prompt.revision)
    assert [v["revision"] for v in (await client.get(path + "/versions?limit=1")).json()] == [2]
    async with db.async_session_factory() as session:
        audit = await session.scalar(
            select(AdminAuditEvent).where(
                AdminAuditEvent.resource_id == created["id"], AdminAuditEvent.action == "agent.restore"
            )
        )
        assert audit.after["restored_from_revision"] == 1
        assert audit.after["revision"] == 3
        assert "host-only-secret" not in json.dumps({"before": audit.before, "after": audit.after})
        after_tools = (
            await session.execute(
                text(
                    "SELECT tool_id::text, config, (archived_at IS NULL) AS is_active, assignment_source FROM "
                    "agent_tools WHERE agent_id=:id ORDER BY tool_id"
                ),
                {"id": created["id"]},
            )
        ).all()
        assert after_tools == before_tools
        main = await session.scalar(text("SELECT id FROM agents WHERE name=:name"), {"name": MAIN_AGENT_NAME})
    system = await client.get(f"/api/v1/agents/{main}/versions")
    assert (system.status_code, system.json()["code"]) == (409, "agent_system_readonly")
    actor[0] = authenticated_principal_fixture(
        user_id=canonical_test_user_id("agent-history-member"), tenant_name=owner.tenant_name, token_scopes=()
    )
    assert (await client.get(path + "/versions/1")).status_code == 403


async def test_agent_source_history_and_audit_rollback_together_and_concurrent_restore_has_one_winner(history_api):
    client, _owner, _actor = history_api
    created = await create(client)
    db = await get_database()
    path = "/api/v1/agents/" + created["id"]

    def reject_audit(_conn, _cursor, sql, *_args):
        if "INSERT INTO admin_audit_events" in sql:
            raise RuntimeError("isolated audit unavailable")

    event.listen(db.engine.sync_engine, "before_cursor_execute", reject_audit)
    try:
        with pytest.raises(RuntimeError, match="isolated audit unavailable"):
            await client.patch(path, json={"expected_revision": 1, "description": "Must roll back"})
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", reject_audit)
    assert (await AgentDefinitionStore(db).get_agent(created["id"])).revision == 1
    async with db.async_session_factory() as session:
        assert (
            await session.scalars(
                select(AgentDefinitionVersion).where(AgentDefinitionVersion.agent_id == created["id"])
            )
        ).all() == []
    assert (await client.patch(path, json={"expected_revision": 1, "description": "Second"})).status_code == 200
    result = await asyncio.gather(
        *(client.post(path + "/versions/1/restore", json={"expected_revision": 2}) for _ in range(2))
    )
    assert sorted(r.status_code for r in result) == [200, 409]
    loser = next(r for r in result if r.status_code == 409)
    assert loser.json()["details"]["current_revision"] == 3
    assert (await AgentDefinitionStore(db).get_agent(created["id"])).revision == 3


async def test_programmatic_agent_edits_and_idempotent_upserts_retain_exact_prior_settings(history_api):
    client, _owner, _actor = history_api
    created = await create(client)
    db = await get_database()
    updated = await AgentCatalogStore(db).update_agent(created["id"], {"description": "Programmatic"})
    assert updated.revision == 2
    same = await AgentDefinitionStore(db).upsert_agent({"agent_id": created["id"], "description": "Programmatic"})
    assert same.revision == 2
    changed = await AgentDefinitionStore(db).upsert_agent({"agent_id": created["id"], "description": "Replacement"})
    assert changed.revision == 3
    with pytest.raises(ValueError, match="revision is server-managed"):
        await AgentCatalogStore(db).update_agent(created["id"], {"revision": 99})
    with pytest.raises(ValueError, match="revision is server-managed"):
        await AgentDefinitionStore(db).upsert_agent({"agent_id": created["id"], "revision": 99})
    assert (await AgentDefinitionStore(db).get_agent(created["id"])).revision == 3
    async with db.async_session_factory() as session:
        rows = (
            await session.scalars(
                select(AgentDefinitionVersion)
                .where(AgentDefinitionVersion.agent_id == created["id"])
                .order_by(AgentDefinitionVersion.revision)
            )
        ).all()
        assert [
            (row.revision, row.document["definition"]["description"], row.superseded_by_user_id) for row in rows
        ] == [(1, "Original guidance", None), (2, "Programmatic", None)]


async def test_agent_history_upgrade_preserves_populated_source_without_rewrite_and_refuses_loss(
    history_api, monkeypatch
):
    migration = importlib.import_module("agentflow_core.migrations.versions.0411_agent_definition_versions")
    db = await get_database()
    schema = "agent_history_upgrade_" + uuid4().hex
    async with db.engine.connect() as connection:
        transaction = await connection.begin()
        try:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.execute(
                text(f'CREATE TABLE "{schema}".agents (id varchar(255) PRIMARY KEY, description text NOT NULL)')
            )
            await connection.execute(
                text(
                    f'INSERT INTO "{schema}".agents '
                    "SELECT md5(i::text), repeat(i::text,1000) FROM generate_series(1,1000) i"
                )
            )
            await connection.execute(text(f'SET LOCAL search_path TO "{schema}", public'))
            before = (await connection.execute(text("SELECT id, description FROM agents ORDER BY id"))).all()
            old_file = await connection.scalar(text("SELECT pg_relation_filenode('agents'::regclass)"))

            def upgrade(sync_connection):
                monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(sync_connection)))
                migration.upgrade()

            await connection.run_sync(upgrade)
            assert (await connection.execute(text("SELECT id, description FROM agents ORDER BY id"))).all() == before
            assert await connection.scalar(text("SELECT pg_relation_filenode('agents'::regclass)")) == old_file
            assert await connection.scalar(text("SELECT count(*) FROM agents WHERE revision=1")) == 1000
            await connection.execute(
                text(
                    "INSERT INTO agent_definition_versions (agent_id,revision,document) "
                    "SELECT id,1,'{}'::jsonb FROM agents LIMIT 1"
                )
            )

            def downgrade(sync_connection):
                monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(sync_connection)))
                with pytest.raises(RuntimeError, match="populated agent history"):
                    migration.downgrade()

            await connection.run_sync(downgrade)
            assert await connection.scalar(text("SELECT count(*) FROM agent_definition_versions")) == 1
        finally:
            await transaction.rollback()


async def test_agent_restore_cannot_reenable_a_model_removed_from_current_workspace_policy(history_api):
    from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service

    client, owner, _actor = history_api
    db = await get_database()
    selected, retained = "openai/gpt-5.4", "openai/gpt-5.4-mini"
    async with db.async_session_factory() as session:
        await session.execute(
            text(
                "UPDATE tenant_config SET llm_enabled_models=CAST(:models AS jsonb), default_council_models='[]'::jsonb"
            ),
            {"models": json.dumps([selected, retained])},
        )
        await session.commit()
    get_tenant_llm_service()._invalidate_tenant_caches(owner.tenant_name)
    created = await create(client)
    path = "/api/v1/agents/" + created["id"]
    first = await client.patch(path, json={"expected_revision": 1, "llm_config": {"model": selected}})
    assert first.status_code == 200, first.text
    second = await client.patch(path, json={"expected_revision": 2, "llm_config": {"model": retained}})
    assert second.status_code == 200, second.text
    async with db.async_session_factory() as session:
        await session.execute(
            text("UPDATE tenant_config SET llm_enabled_models=CAST(:models AS jsonb)"),
            {"models": json.dumps([retained])},
        )
        await session.commit()
    get_tenant_llm_service()._invalidate_tenant_caches(owner.tenant_name)
    rejected = await client.post(path + "/versions/2/restore", json={"expected_revision": 3})
    assert (rejected.status_code, rejected.json()["code"]) == (422, "agent_invalid"), rejected.text
    current = await AgentDefinitionStore(db).get_agent(created["id"])
    assert (current.revision, current.llm_config["model"]) == (3, retained)
    async with db.async_session_factory() as session:
        assert (
            await session.scalars(
                select(AgentDefinitionVersion.revision)
                .where(AgentDefinitionVersion.agent_id == created["id"])
                .order_by(AgentDefinitionVersion.revision)
            )
        ).all() == [1, 2]
        assert (
            await session.scalar(
                select(AdminAuditEvent.id).where(
                    AdminAuditEvent.resource_id == created["id"], AdminAuditEvent.action == "agent.restore"
                )
            )
            is None
        )


async def test_restored_context_is_exact_on_normal_detail_but_other_catalog_rows_stay_trimmed(history_api):
    from agentflow_core.agents.catalog import list_agent_catalog

    client, _owner, _actor = history_api
    created, other = await create(client), await create(client)
    path = "/api/v1/agents/" + created["id"]
    context = {"source_note": "Retained private authored context", "nested": {"hours": [1, 2, 3]}}
    assert (await client.patch(path, json={"expected_revision": 1, "additional_context": context})).status_code == 200
    assert (
        await client.patch(path, json={"expected_revision": 2, "additional_context": {"new": "Different"}})
    ).status_code == 200
    assert (
        await client.patch(
            "/api/v1/agents/" + other["id"],
            json={"expected_revision": 1, "additional_context": {"other": "Keep catalog trimmed"}},
        )
    ).status_code == 200
    restored = await client.post(path + "/versions/2/restore", json={"expected_revision": 3})
    assert restored.status_code == 200, restored.text
    assert restored.json()["additional_context"] == context
    detail = await client.get(path)
    assert detail.status_code == 200
    assert detail.json()["additional_context"] == context
    registry = DatabaseBackedRegistry(cache_enabled=False)
    ordinary = {entry.config.id: entry.config for entry, _listed in await list_agent_catalog(registry)}
    assert ordinary[created["id"]].additional_context == {}
    assert ordinary[other["id"]].additional_context == {}
    targeted = {
        entry.config.id: entry.config
        for entry, _listed in await list_agent_catalog(registry, detail_agent_id=created["id"])
    }
    assert targeted[created["id"]].additional_context == context
    assert targeted[other["id"]].additional_context == {}


async def test_agent_create_delete_audit_commits_with_source_history_and_origin(history_api):
    import hashlib

    from agentflow_core.agents.configuration_service import AgentConfigurationService
    from agentflow_core.database.migration_models import Agent as AgentModel, PromptConfig

    client, owner, actor = history_api
    db = await get_database()
    name = "AtomicAgentAudit" + uuid4().hex[:10]
    payload = {
        "name": name,
        "description": "private-agent-definition-sentinel",
        "tool_ids": [],
        "skill_ids": [],
        "artifact_type_ids": [],
        "knowledge_base_ids": [],
        "parent_ids": [],
        "prompt_block_ids": [],
        "mention_type_ids": [],
    }

    def reject_audit(_connection, _cursor, statement, _parameters, _context, _many):
        if "INSERT INTO admin_audit_events" in statement:
            raise RuntimeError("Agent audit fixture unavailable")

    event.listen(db.engine.sync_engine, "before_cursor_execute", reject_audit)
    try:
        with pytest.raises(RuntimeError, match="Agent audit fixture unavailable"):
            await client.post("/api/v1/agents", json=payload)
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", reject_audit)
    async with db.async_session_factory() as session:
        assert await session.scalar(select(AgentModel.id).where(AgentModel.name == name)) is None

    response = await client.post("/api/v1/agents", json=payload)
    assert response.status_code == 201, response.text
    id = response.json()["id"]
    stored = await AgentDefinitionStore(db).get_agent(id)
    digest = hashlib.sha256(
        json.dumps(stored.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()
    async with db.async_session_factory() as session:
        created = await session.scalar(
            select(AdminAuditEvent).where(AdminAuditEvent.resource_id == id, AdminAuditEvent.action == "agent.create")
        )
        assert (created.tenant_name, created.actor_user_id, created.actor_principal_type) == (
            owner.tenant_name,
            owner.user_id,
            "user",
        )
        assert created.before is None and created.after["definition_sha256"] == digest
        assert "private-agent-definition-sentinel" not in json.dumps(created.after)
        assert (
            await session.scalar(
                text(
                    "SELECT definition_sha256 FROM catalog_origin_receipts "
                    "WHERE resource_kind='agent' AND resource_id=:id"
                ),
                {"id": id},
            )
            == digest
        )
    origin_path = f"/api/v1/catalog/agent/{id}/origin"
    origin = await client.get(origin_path)
    assert origin.status_code == 200, origin.text
    assert origin.json()["surface"] == "catalog_api" and origin.json()["definition_sha256"] == digest
    assert origin.json()["model_evidence"] == "unrecorded" and origin.json()["model_name"] is None
    assert origin.json()["conversation_id"] is None and origin.json()["can_open_conversation"] is False
    assert "private-agent-definition-sentinel" not in origin.text
    actor[0] = owner.model_copy(update={"token_scopes": []})
    assert (await client.get(origin_path)).status_code == 403
    actor[0] = owner
    path = "/api/v1/agents/" + id
    changed = await client.patch(path, json={"description": "Private changed guidance", "expected_revision": 1})
    assert changed.status_code == 200 and changed.json()["revision"] == 2
    current = await AgentDefinitionStore(db).get_agent(id)
    foreign = owner.model_copy(update={"tenant_name": "different-tenant"})
    for operation in (
        lambda: AgentConfigurationService.update_agent(id, {"description": "Must not apply"}, audit_principal=foreign),
        lambda: AgentConfigurationService.delete_agent(id, audit_principal=foreign),
        lambda: AgentConfigurationService.create_agent(
            user_id="different-writer",
            name="NeverWritten",
            description="",
            tool_ids=[],
            kb_ids=[],
            skill_ids=[],
            artifact_ids=[],
            guardrail_ids=[],
            parent_ids=[],
            audit_principal=owner,
        ),
    ):
        with pytest.raises(ValueError, match="audit actor does not match"):
            await operation()
    event.listen(db.engine.sync_engine, "before_cursor_execute", reject_audit)
    try:
        with pytest.raises(RuntimeError, match="Agent audit fixture unavailable"):
            await client.delete(path)
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", reject_audit)
    async with db.async_session_factory() as session:
        assert await session.scalar(select(AgentModel.id).where(AgentModel.id == id)) == id
        assert (
            await session.scalar(select(AgentDefinitionVersion.revision).where(AgentDefinitionVersion.agent_id == id))
            == 1
        )
        assert await session.scalar(select(PromptConfig.agent_id).where(PromptConfig.agent_id == id)) == id
        assert (
            await session.scalar(
                select(AdminAuditEvent.id).where(
                    AdminAuditEvent.resource_id == id, AdminAuditEvent.action == "agent.delete"
                )
            )
            is None
        )
    assert (await client.get(path)).json()["description"] == "Private changed guidance"
    assert (await client.delete(path)).status_code == 204
    assert (await client.get(path)).status_code == 404
    assert (await client.get(origin_path)).status_code == 404
    async with db.async_session_factory() as session:
        deleted = await session.scalar(
            select(AdminAuditEvent).where(AdminAuditEvent.resource_id == id, AdminAuditEvent.action == "agent.delete")
        )
        assert (
            deleted.before["definition_sha256"]
            == hashlib.sha256(
                json.dumps(current.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), default=str).encode()
            ).hexdigest()
        )
        assert deleted.after is None and deleted.actor_user_id == owner.user_id
        assert "Private changed guidance" not in json.dumps(deleted.before)
        assert (
            await session.scalar(select(AgentDefinitionVersion.agent_id).where(AgentDefinitionVersion.agent_id == id))
            is None
        )


async def test_identity_scoped_alias_and_combined_settings_save_share_audit_transaction(history_api):
    from sqlalchemy import delete

    from agentflow_core.database.migration_models import TenantConfigModel
    from agentflow_core.settings.tenant_config_service import set_agent_display_name_override
    from agentflow_core.settings.tenant_config_store import get_agent_display_name_overrides

    client, owner, actor = history_api
    created = await create(client, parent_ids=[], prompt_block_ids=[])
    id, name = created["id"], created["name"]
    path = "/api/v1/agents/" + id
    db = await get_database()
    actor[0] = owner.model_copy(update={"token_scopes": [agents.AGENT_IDENTITY_WRITE_SCOPE]})

    def reject_identity_audit(_connection, _cursor, statement, parameters, _context, _many):
        if "INSERT INTO admin_audit_events" in statement and "agent.identity.update" in parameters:
            raise RuntimeError("Identity audit fixture unavailable")

    event.listen(db.engine.sync_engine, "before_cursor_execute", reject_identity_audit)
    try:
        with pytest.raises(RuntimeError, match="Identity audit fixture unavailable"):
            await client.patch(path, json={"display_name_override": "Must roll back", "expected_revision": 1})
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", reject_identity_audit)
    assert (await get_agent_display_name_overrides()).get(name) is None
    actor[0] = owner
    event.listen(db.engine.sync_engine, "before_cursor_execute", reject_identity_audit)
    try:
        with pytest.raises(RuntimeError, match="Identity audit fixture unavailable"):
            await client.patch(
                path,
                json={
                    "description": "Must roll back too",
                    "display_name_override": "Private alias",
                    "expected_revision": 1,
                },
            )
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", reject_identity_audit)
    assert (await AgentDefinitionStore(db).get_agent(id)).description == "Original guidance"
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(select(AgentDefinitionVersion.revision).where(AgentDefinitionVersion.agent_id == id))
            is None
        )
        assert (
            await session.scalar(
                select(AdminAuditEvent.id).where(
                    AdminAuditEvent.resource_id == id, AdminAuditEvent.action == "agent.update"
                )
            )
            is None
        )
    actor[0] = owner.model_copy(update={"token_scopes": [agents.AGENT_IDENTITY_WRITE_SCOPE]})
    saved = await client.patch(path, json={"display_name_override": "Research label", "expected_revision": 1})
    assert saved.status_code == 200, saved.text
    assert (saved.json()["display_name_override"], saved.json()["name"], saved.json()["revision"]) == (
        "Research label",
        name,
        1,
    )
    stale = await client.patch(path, json={"display_name_override": "Stale label", "expected_revision": 2})
    assert stale.status_code == 409 and stale.json()["code"] == "agent_revision_conflict"
    cleared = await client.patch(path, json={"display_name_override": None, "expected_revision": 1})
    assert cleared.status_code == 200 and cleared.json()["display_name_override"] is None
    async with db.async_session_factory() as session:
        audits = (
            await session.scalars(
                select(AdminAuditEvent)
                .where(AdminAuditEvent.resource_id == id, AdminAuditEvent.action == "agent.identity.update")
                .order_by(AdminAuditEvent.created_at)
            )
        ).all()
        assert len(audits) == 2 and all(row.actor_user_id == owner.user_id for row in audits)
        assert "Research label" not in json.dumps([{"before": row.before, "after": row.after} for row in audits])
        assert audits[0].after == audits[1].before
        # The programmatic singleton upsert contract is also real PostgreSQL coverage,
        # replacing old tests that only counted SQL string fragments.
        await session.execute(delete(TenantConfigModel))
        await session.commit()
    await asyncio.gather(
        set_agent_display_name_override("AuditOne", "One", updated_by=owner.user_id),
        set_agent_display_name_override("AuditTwo", "Two", updated_by=owner.user_id),
    )
    assert await get_agent_display_name_overrides() == {"AuditOne": "One", "AuditTwo": "Two"}
    await set_agent_display_name_override("AuditOne", None, updated_by=owner.user_id)
    assert await get_agent_display_name_overrides() == {"AuditTwo": "Two"}
