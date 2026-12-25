"""Prior physical source restores atomically while live grants and host credentials stay current."""

import asyncio
import hashlib
import importlib
import json
import threading
from uuid import UUID, uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import event, select, text

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import tool_versions, tools
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.connections.key_provider import get_key_provider
from agentflow_core.connections.workspace_keys import resolve_tenant_workspace_api_key, save_workspace_api_key
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.migration_models import AdminAuditEvent, ToolDefinitionVersion
from agentflow_core.exceptions import ToolError
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.tools.history import tool_definition_document
from agentflow_core.tools.sandbox.credential_policy import SandboxSourceIdentity, raw_credential_admission
from agentflow_core.tools.sandbox.worker_pool import shutdown_sandbox_worker_pool
from agentflow_core.tools.tool_service import ToolService
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
async def tool_history_api(processing_tenant):
    db = await get_database()
    await bootstrap_tenant(db)
    owner = authenticated_principal_fixture(
        user_id=canonical_test_user_id("tool-history-owner"),
        tenant_name=processing_tenant,
        token_scopes=("agentflow:admin",),
    )
    actor = [owner]
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(tools.router, prefix="/api/v1")
    app.include_router(tool_versions.router, prefix="/api/v1")
    app.dependency_overrides[tools.get_current_user] = lambda: actor[0]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        try:
            yield client, owner, actor
        finally:
            await shutdown_sandbox_worker_pool()


def code(name: str, revision: int) -> str:
    return f"export function {name}(value: string) {{ return {{ value, revision: {revision} }}; }}"


async def create(client, *, agent_id=None):
    name = "history_" + uuid4().hex[:16]
    response = await client.post(
        "/api/v1/tools",
        json={
            "name": name,
            "description": "Original guidance",
            "function_code": code(name, 1),
            "auth": "service",
            "integration_dependencies": [{"integration_id": "perplexity", "mode": "required"}],
            "agent_ids": [agent_id] if agent_id else [],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_tool_history_restores_source_without_rewinding_policy_credentials_or_assignments(
    tool_history_api, monkeypatch
):
    client, owner, actor = tool_history_api
    db = await get_database()
    monkeypatch.setenv("ENCRYPTION_KEY", "ab" * 32)
    agent_id = str(uuid4())
    await AgentCatalogStore(db).create_agent(
        AgentConfig(id=agent_id, name="HistoryAgent" + uuid4().hex, is_system_agent=False)
    )
    get_key_provider.cache_clear()
    async with tenant_context(owner.tenant_name), db.async_session_factory() as session:
        await save_workspace_api_key(
            session,
            provider_id="perplexity",
            fields={"api_key": "host-only-secret"},
            saved_by=owner.user_id,
            audit_principal=owner,
        )
        await session.commit()
    tool = await create(client, agent_id=agent_id)
    endpoint = f"/api/v1/tools/{tool['id']}"
    original = await ToolService.get_tool(tool["id"])
    assert original is not None
    changed = await client.patch(
        endpoint,
        json={
            "expected_revision": 1,
            "function_code": code(tool["name"], 2),
            "description": "Changed guidance",
            "available": False,
            "approval_required": True,
            "approval_timeout": 30,
            "locked_arguments": {"value": "fixed-private-sample"},
        },
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["revision"] == 2
    previous_response = await client.get(endpoint + "/versions/1")
    assert previous_response.status_code == 200, previous_response.text
    previous = previous_response.json()
    assert previous["function_code"] == original.function_code
    assert previous["provenance"]["source_sha256"] == hashlib.sha256(original.function_code.encode()).hexdigest()
    assert (
        not {"locked_arguments", "bound_arguments", "require_approval", "approval_timeout"}
        & previous["configuration"].keys()
    )
    listing = await client.get(endpoint + "/versions")
    assert listing.status_code == 200
    assert [(v["revision"], v["superseded_by_user_id"]) for v in listing.json()] == [(1, owner.user_id)]
    assert (await client.get(endpoint + "/versions?before_revision=1")).json() == []
    comparison_response = await client.get(endpoint + "/versions/1/comparison")
    assert comparison_response.status_code == 200, comparison_response.text
    comparison = comparison_response.json()
    assert comparison["current_revision"] == 2
    assert {v["field"] for v in comparison["changes"]} >= {"description", "function_code", "provenance.source_sha256"}
    # A runtime session is no tool author, even for the tool's creator.
    actor[0] = authenticated_principal_fixture(
        user_id=owner.user_id, tenant_name=owner.tenant_name, token_scopes=(), token_use="runtime_session"
    )

    async def forbidden_database():
        raise AssertionError("Unauthorized readers must not initialize a tenant database")

    with monkeypatch.context() as denied_database:
        denied_database.setattr(tool_versions, "get_database", forbidden_database)
        assert (await client.get(endpoint + "/versions/1")).status_code == 403
    actor[0] = owner
    assert (await client.get(endpoint + f"/versions/{2**63}/comparison")).status_code == 422
    assert (await client.post(endpoint + "/versions/1/restore", json={"expected_revision": 1})).status_code == 409
    # A persisted post-retirement fixture: restoring source cannot undo this tenant capability decision.
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            text("UPDATE sandbox_credential_policy SET retired_at=now(),inventory_sha256=:sha WHERE singleton"),
            {"sha": "a" * 64},
        )
    restored = await client.post(endpoint + "/versions/1/restore", json={"expected_revision": 2})
    assert restored.status_code == 200, restored.text
    payload = restored.json()
    assert (payload["revision"], payload["available"], payload["approval_required"], payload["approval_timeout"]) == (
        3,
        False,
        True,
        30,
    )
    assert payload["locked_arguments"] == {"value": "fixed-private-sample"}
    assert [a["id"] for a in payload["agents"]] == [agent_id]
    current = await ToolService.get_tool(tool["id"])
    assert current is not None and current.function_code == original.function_code
    assert (await resolve_tenant_workspace_api_key(owner.tenant_name, provider_id="perplexity")).value(
        "api_key"
    ) == "host-only-secret"
    history = (await client.get(endpoint + "/versions/2")).json()
    assert "fixed-private-sample" not in json.dumps(history)
    assert "host-only-secret" not in json.dumps(history)
    identity = SandboxSourceIdentity.capture(current.id, current.function_code, current.configuration, current.metadata)
    with pytest.raises(ToolError) as denied:
        async with raw_credential_admission(
            identity, tenant_id=owner.tenant_name, tool_name=current.name, runtime="deno"
        ):
            pytest.fail("A restore must not restore raw credential authority")
    assert denied.value.error_type == "INTEGRATION_RAW_CREDENTIALS_RETIRED"
    async with db.async_session_factory() as session:
        audits = (
            await session.scalars(
                select(AdminAuditEvent).where(
                    AdminAuditEvent.resource_id == tool["id"], AdminAuditEvent.action == "tool.restore"
                )
            )
        ).all()
        assert len(audits) == 1
        assert audits[0].after["restored_from_revision"] == 1
        assert audits[0].before["revision"] == 2
        assert audits[0].after["revision"] == 3
        assert "host-only-secret" not in json.dumps(audits[0].after)
        assert (
            await session.execute(text("SELECT retired_at IS NOT NULL FROM sandbox_credential_policy"))
        ).scalar_one() is True


async def test_failed_audit_rolls_back_source_and_history_and_concurrent_restores_have_one_winner(tool_history_api):
    client, owner, _actor = tool_history_api
    tool = await create(client)
    endpoint = f"/api/v1/tools/{tool['id']}"
    changed = await client.patch(endpoint, json={"expected_revision": 1, "function_code": code(tool["name"], 2)})
    assert changed.status_code == 200, changed.text
    db = await get_database()

    def fail_audit(_conn, _cursor, sql, *_):
        if "INSERT INTO admin_audit_events" in sql:
            raise RuntimeError("Audit unavailable")

    event.listen(db.engine.sync_engine, "before_cursor_execute", fail_audit)
    try:
        with pytest.raises(RuntimeError, match="Audit unavailable"):
            await client.post(endpoint + "/versions/1/restore", json={"expected_revision": 2})
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", fail_audit)
    current = await ToolService.get_tool(tool["id"])
    assert current is not None and current.metadata["version"] == 2
    assert current.function_code == code(tool["name"], 2)
    async with db.async_session_factory() as session:
        assert (
            await session.scalars(
                select(ToolDefinitionVersion.revision)
                .where(ToolDefinitionVersion.tool_id == UUID(tool["id"]))
                .order_by(ToolDefinitionVersion.revision)
            )
        ).all() == [1]
    results = await asyncio.gather(
        *[client.post(endpoint + "/versions/1/restore", json={"expected_revision": 2}) for _ in range(2)]
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    conflict = next(response for response in results if response.status_code == 409)
    assert conflict.json()["code"] == "tool_revision_conflict"
    assert conflict.json()["details"]["current_revision"] == 3
    current = await ToolService.get_tool(tool["id"])
    assert current is not None and current.metadata["version"] == 3
    listing = (await client.get(endpoint + "/versions")).json()
    assert [v["revision"] for v in listing] == [2, 1]


async def test_history_migration_preserves_populated_definitions_and_legacy_grants_and_refuses_loss(
    tool_history_api, monkeypatch
):
    client, _owner, _actor = tool_history_api
    created = await create(client)
    tool = await ToolService.get_tool(created["id"])
    assert tool is not None
    migration = importlib.import_module("agentflow_core.migrations.versions.0407_tool_definition_versions")
    schema = "history_upgrade_" + uuid4().hex
    db = await get_database()
    async with db.engine.connect() as connection:
        transaction = await connection.begin()
        try:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.execute(
                text(f'CREATE TABLE "{schema}".tools (LIKE public.tools INCLUDING ALL EXCLUDING GENERATED)')
            )
            await connection.execute(
                text(f'INSERT INTO "{schema}".tools SELECT * FROM public.tools WHERE id=CAST(:id AS uuid)'),
                {"id": tool.id},
            )
            await connection.execute(
                text(
                    f'CREATE TABLE "{schema}".sandbox_legacy_credential_grants '
                    "(LIKE public.sandbox_legacy_credential_grants INCLUDING ALL)"
                )
            )
            await connection.execute(
                text(f'INSERT INTO "{schema}".sandbox_legacy_credential_grants VALUES (CAST(:id AS uuid))'),
                {"id": tool.id},
            )
            await connection.execute(text(f'SET LOCAL search_path TO "{schema}", public'))
            before = (await connection.execute(text("SELECT to_jsonb(t) FROM tools t"))).scalar_one()

            def upgrade(sync_connection):
                monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(sync_connection)))
                migration.upgrade()

            await connection.run_sync(upgrade)
            assert (await connection.execute(text("SELECT to_jsonb(t) FROM tools t"))).scalar_one() == before
            assert (
                await connection.execute(text("SELECT tool_id::text FROM sandbox_legacy_credential_grants"))
            ).scalar_one() == tool.id
            await connection.execute(
                text(
                    "INSERT INTO tool_definition_versions(tool_id,revision,document) "
                    "VALUES(CAST(:id AS uuid),1,CAST(:doc AS jsonb))"
                ),
                {"id": tool.id, "doc": tool_definition_document(tool).model_dump_json()},
            )

            def refuse_downgrade(sync_connection):
                monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(sync_connection)))
                migration.downgrade()

            with pytest.raises(RuntimeError, match="populated tool history must be retained"):
                await connection.run_sync(refuse_downgrade)
            assert (await connection.execute(text("SELECT count(*) FROM tool_definition_versions"))).scalar_one() == 1
        finally:
            await transaction.rollback()


async def test_archived_registration_retains_source_but_not_legacy_authority_or_foreign_ownership(
    tool_history_api, monkeypatch
):
    client, owner, _actor = tool_history_api
    db = await get_database()
    original = await create(client)
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            text("INSERT INTO sandbox_legacy_credential_grants(tool_id) VALUES(CAST(:id AS uuid))"),
            {"id": original["id"]},
        )
        await session.execute(
            text(
                "UPDATE tools SET extra_metadata=extra_metadata || CAST(:metadata AS jsonb) WHERE id=CAST(:id AS uuid)"
            ),
            {"id": original["id"], "metadata": json.dumps({"previous_registration": True})},
        )
    assert (await client.delete(f"/api/v1/tools/{original['id']}")).status_code == 204
    get_by_name = ToolService.get_tool_by_name
    both_read = asyncio.Event()
    readers = 0

    async def archived_snapshot(name, *, session=None, include_archived=False):
        nonlocal readers
        row = await get_by_name(name, session=session, include_archived=include_archived)
        if name == original["name"] and row is not None and row.archived_at is not None:
            readers += 1
            if readers == 2:
                both_read.set()
            await asyncio.wait_for(both_read.wait(), 5)
        return row

    monkeypatch.setattr(ToolService, "get_tool_by_name", archived_snapshot)

    def registration(revision):
        return {
            "name": original["name"],
            "description": "Explicit new registration",
            "function_code": code(original["name"], revision),
            "auth": "service",
        }

    responses = await asyncio.gather(
        *[client.post("/api/v1/tools", json=registration(revision)) for revision in (2, 3)]
    )
    assert sorted(response.status_code for response in responses) == [201, 409]
    conflict = next(response for response in responses if response.status_code == 409)
    assert conflict.json()["code"] == "tool_registration_conflict"
    winner = next(response.json() for response in responses if response.status_code == 201)
    assert winner["id"] == original["id"]
    current = await ToolService.get_tool(original["id"])
    assert current is not None and current.metadata["version"] == 2
    assert "previous_registration" not in current.metadata
    archived = await client.get(f"/api/v1/tools/{current.id}/versions/1")
    assert archived.status_code == 200, archived.text
    assert archived.json()["function_code"] == code(original["name"], 1)
    async with db.async_session_factory() as session:
        assert (
            await session.execute(
                text("SELECT count(*) FROM sandbox_legacy_credential_grants WHERE tool_id=CAST(:id AS uuid)"),
                {"id": current.id},
            )
        ).scalar_one() == 0
    identity = SandboxSourceIdentity.capture(current.id, current.function_code, current.configuration, current.metadata)
    with pytest.raises(ToolError) as denied:
        async with raw_credential_admission(
            identity, tenant_id=owner.tenant_name, tool_name=current.name, runtime="deno"
        ):
            pytest.fail("A new registration must not inherit the old tool's raw credential grant")
    assert denied.value.error_type == "INTEGRATION_RAW_CREDENTIALS_RETIRED"
    for source, created_via in (("toolkit", "toolkit_import"), ("custom", "custom_api_integration")):
        name = "owned_" + uuid4().hex[:16]
        owned_id = str(uuid4())
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                text(
                    "INSERT INTO tools(id,name,source,is_public,configuration,extra_metadata,archived_at) "
                    "VALUES(CAST(:id AS uuid),:name,:source,true,'{}'::jsonb,CAST(:metadata AS jsonb),now())"
                ),
                {"id": owned_id, "name": name, "source": source, "metadata": json.dumps({"created_via": created_via})},
            )
        rejected = await client.post(
            "/api/v1/tools",
            json={"name": name, "description": "Different owner", "function_code": code(name, 4), "auth": "service"},
        )
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["code"] == "tool_name_taken"
        unchanged = await ToolService.get_tool(owned_id)
        assert unchanged is not None and unchanged.source == source and unchanged.archived_at is not None


async def test_definition_audit_uses_locked_state_after_another_admin_changes_live_policy(
    tool_history_api, monkeypatch
):
    client, owner, actor = tool_history_api
    created = await create(client)
    endpoint = f"/api/v1/tools/{created['id']}"
    prepared, release = threading.Event(), threading.Event()
    prepare = tools.resolve_sandbox_runtime

    def pause_after_preparing(**kwargs):
        # The definition update resolves its runtime before it locks the tool row.
        result = prepare(**kwargs)
        prepared.set()
        if not release.wait(5):
            raise TimeoutError("The concurrent policy update did not complete")
        return result

    monkeypatch.setattr(tools, "resolve_sandbox_runtime", pause_after_preparing)
    updating = asyncio.create_task(
        client.patch(endpoint, json={"expected_revision": 1, "description": "Revised guidance"})
    )
    try:
        assert await asyncio.to_thread(prepared.wait, 5)
        actor[0] = authenticated_principal_fixture(
            user_id=canonical_test_user_id("concurrent-tool-policy-admin"),
            tenant_name=owner.tenant_name,
            token_scopes=("agentflow:admin",),
        )
        policy = await client.patch(
            endpoint, json={"expected_revision": 1, "available": False, "approval_required": True}
        )
        assert policy.status_code == 200, policy.text
        actor[0] = owner
        release.set()
        changed = await updating
        assert changed.status_code == 200, changed.text
        assert (changed.json()["available"], changed.json()["approval_required"], changed.json()["revision"]) == (
            False,
            True,
            2,
        )
    finally:
        release.set()
    db = await get_database()
    async with db.async_session_factory() as session:
        audits = (
            await session.scalars(
                select(AdminAuditEvent).where(
                    AdminAuditEvent.resource_id == created["id"],
                    AdminAuditEvent.action == "tool.update",
                )
            )
        ).all()
    edit = next(audit for audit in audits if audit.after["revision"] == 2)
    assert edit.actor_user_id == owner.user_id
    assert edit.before["available"] is False
    assert edit.after["available"] is False
