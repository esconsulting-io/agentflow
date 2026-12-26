"""Portable agents preserve authored behavior while rebinding all installation resources atomically."""

from copy import deepcopy
import json
from uuid import uuid4

from fastapi import FastAPI
import httpx
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import event, text

from agentflow_core.agent_catalog.shared_registry import set_agent_registry
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import (
    agent_portability as portability,
    agents,
    execution as execution_routes,
    knowledge_bases_catalog,
    prompt_blocks,
    tools,
)
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.artifacts.defaults import artifact_id_for
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.evaluation_config_integrity import capture_configuration
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.context.tool_context import current_auth_principal
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.guardrails.constants import PII_GUARDRAIL_ID
from agentflow_core.skills.defaults import skill_id_for
from agentflow_core.tools.tool_service import ToolService
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.provider_http import block_external_provider_http  # noqa: F401
from tests.integration.test_agent_lab_durable_dispatch import fake_lab_provider  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
async def portable_api(catalog_tenant, monkeypatch):
    async with catalog_tenant("OPENAI_API_KEY", "ANTHROPIC_API_KEY") as tenant:
        from agentflow_core.app.asgi import reasoning_not_supported_handler
        from agentflow_core.llm.reasoning import ReasoningNotSupportedError

        db = await get_database()
        set_agent_registry(DatabaseBackedRegistry(cache_enabled=False))
        owner = authenticated_principal_fixture(
            user_id=canonical_test_user_id("portable-agent-owner"),
            tenant_name=tenant,
            token_scopes=("agentflow:admin",),
        )
        actor = [owner]
        app = FastAPI()
        app.add_exception_handler(ApiError, api_error_handler)
        app.add_exception_handler(ReasoningNotSupportedError, reasoning_not_supported_handler)
        for router in (
            agents.router,
            portability.router,
            prompt_blocks.router,
            tools.router,
            knowledge_bases_catalog.router,
            execution_routes.router,
        ):
            app.include_router(router, prefix="/api/v1")

        @app.middleware("http")
        async def request_identity(request, call_next):
            token = current_auth_principal.set(actor[0])
            try:
                return await call_next(request)
            finally:
                current_auth_principal.reset(token)

        app.dependency_overrides[agents.get_current_user] = lambda: actor[0]
        app.dependency_overrides[get_current_principal] = lambda: actor[0]
        app.dependency_overrides[prompt_blocks._require_scoped_prompt_block_admin] = lambda: actor[0]
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                yield client, owner, actor, db
        finally:
            set_agent_registry(None)


async def _create(client, **fields):
    response = await client.post(
        "/api/v1/agents",
        json={
            "name": "Portable" + uuid4().hex,
            "description": "Portable authored behavior",
            "tool_ids": [],
            "skill_ids": [],
            "artifact_type_ids": [],
            "knowledge_base_ids": [],
            "prompt_block_ids": [],
            "mention_type_ids": [],
            "parent_ids": [],
            **fields,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _identity_bindings(settings):
    return {
        **{
            kind: {key: key for key in settings[kind]}
            for kind in portability.AgentResourceBindings.model_fields
            if kind != "prompt_chip_agent_names"
        },
        "prompt_chip_agent_names": {
            chip["target_agent_name"]: chip["target_agent_name"]
            for chip in settings["prompt_chips"] or []
            if chip["target_agent_name"] is not None
        },
    }


async def test_agent_export_import_rebinds_behavior_and_rejects_partial_or_inaccessible_imports(portable_api):
    client, owner, actor, db = portable_api
    tools = []
    tool_names = {}
    for _ in range(3):
        tool = await ToolService.create_tool(
            is_public=True,
            user_id=owner.user_id,
            name="portable_choice_" + uuid4().hex,
            description="Choice",
            function_code="export function choice() { return 0; }",
            auth="service",
            sandbox_mode="sugarbun",
            export_name="choice",
            param_names=[],
            args_schema={"type": "object", "properties": {}, "additionalProperties": False},
        )
        tools.append(tool.id)
        tool_names[tool.id] = tool.name
    blocks = []
    for _ in range(2):
        name = "portable_prompt_" + uuid4().hex
        result = await client.post(
            "/api/v1/prompt-blocks", json={"name": name, "type": "static", "body": "Act carefully."}
        )
        assert result.status_code == 201, result.text
        blocks.append(name)
    source_parent, destination_parent, source_child, destination_child = [await _create(client) for _ in range(4)]
    kb = make_knowledge_base(
        name="Portable reference KB", tenant=owner.tenant_name, is_public=True, created_by_user_id=owner.user_id
    )
    await kb.save_to_database()
    source = await _create(
        client,
        parent_ids=[source_parent["id"]],
        sub_agent_ids=[source_child["id"]],
        sub_agent_assignment_overrides={source_child["id"]: {"require_approval": True}},
        tool_ids=[tools[0]],
        skill_ids=[skill_id_for("skill-authoring")],
        artifact_type_ids=[artifact_id_for("draft_skill")],
        knowledge_base_ids=[kb.id],
        mention_type_ids=["system:knowledge_base"],
        prompt_block_ids=[blocks[0]],
        max_turns=0,
        keep_messages=9,
        reply_mode="always",
        additional_context={"instructions": ["Keep the context intact"]},
        animation_type="pulse",
        prompt_chips=[
            {
                "icon": "chat",
                "label": "Ask child",
                "prompt": "Keep the authored request.",
                "target_agent_name": source_child["name"],
            }
        ],
        tool_assignment_overrides={
            tools[0]: {"require_approval": True, "approval_timeout": 60, "execution_timeout": 29}
        },
    )
    assert "locked_arguments" not in source
    assert source["animation_type"] == "pulse"
    assert source["keep_messages"] == 9
    snapshot = await capture_configuration(source["id"], owner.user_id)
    recorded = next(row for row in snapshot.definition["agents"] if row["id"] == source["id"])
    assert recorded["keep_messages"] == 9
    query_counts = []

    def count_query(*_args):
        query_counts[-1] += 1

    assert db.engine is not None

    async def counted_export():
        query_counts.append(0)
        event.listen(db.engine.sync_engine, "before_cursor_execute", count_query)
        try:
            response = await client.get(f"/api/v1/agents/{source['id']}/export")
            return response
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", count_query)

    exported = await counted_export()
    assert exported.status_code == 200, exported.text
    await AgentCatalogStore(db).assign_tool_to_agent(source["id"], tools[2])
    try:
        larger = await counted_export()
        assert larger.status_code == 200, larger.text
        assert len(larger.json()["configuration"]["tool_ids"]) == len(exported.json()["configuration"]["tool_ids"]) + 1
    finally:
        await AgentCatalogStore(db).unassign_tool_from_agent(source["id"], tools[2])
    assert query_counts[0] == query_counts[1]
    assert exported.status_code == 200, exported.text
    document = exported.json()
    settings = document["configuration"]
    assert settings["sub_agent_ids"] == [source_child["id"]]
    assert settings["additional_context"] == {"instructions": ["Keep the context intact"]}
    bindings = _identity_bindings(settings)
    bindings["tool_ids"][tools[0]] = tools[1]
    bindings.update(
        prompt_block_ids={blocks[0]: blocks[1]},
        parent_ids={source_parent["id"]: destination_parent["id"]},
        sub_agent_ids={source_child["id"]: destination_child["id"]},
        prompt_chip_agent_names={source_child["name"]: destination_child["name"]},
    )
    name = "Imported" + uuid4().hex
    payload = {"document": document, "bindings": bindings, "name": name}
    response = await client.post("/api/v1/agents/import", json=payload)
    assert response.status_code == 201, response.text
    imported_id = response.json()["id"]
    detail = await client.get(f"/api/v1/agents/{imported_id}")
    assert detail.status_code == 200, detail.text
    assert "locked_arguments" not in detail.json()
    assert detail.json()["animation_type"] == "pulse"
    assert detail.json()["keep_messages"] == 9
    assert detail.json()["reply_mode"] == "always"
    readback = await client.get(f"/api/v1/agents/{imported_id}/export")
    assert readback.status_code == 200, readback.text
    expected = deepcopy(settings)
    expected["name"] = name
    for kind, mapping in bindings.items():
        if kind == "prompt_chip_agent_names":
            for chip in expected["prompt_chips"]:
                if chip["target_agent_name"] is not None:
                    chip["target_agent_name"] = mapping[chip["target_agent_name"]]
            continue
        expected[kind] = [mapping[key] for key in expected[kind]]
        if kind != "prompt_block_ids":
            expected[kind].sort()
    expected["sub_agent_assignment_overrides"] = {
        destination_child["id"]: settings["sub_agent_assignment_overrides"][source_child["id"]]
    }
    expected["tool_assignment_overrides"] = {
        {**bindings["tool_ids"], **bindings["required_tool_ids"]}[key]: value
        for key, value in settings["tool_assignment_overrides"].items()
    }
    assert readback.json()["configuration"] == expected
    names = {(ref["kind"], ref["id"]): ref["name"] for ref in document["references"]}
    assert names[("tool_ids", tools[0])] == tool_names[tools[0]]
    assert names[("parent_ids", source_parent["id"])] == source_parent["name"]
    assert names[("sub_agent_ids", source_child["id"])] == source_child["name"]
    assert names[("prompt_block_ids", blocks[0])] == blocks[0]
    assert names[("skill_ids", skill_id_for("skill-authoring"))] == "skill-authoring"
    assert names[("artifact_type_ids", artifact_id_for("draft_skill"))] == "draft_skill"
    assert names[("knowledge_base_ids", kb.id)] == "Portable reference KB"
    assert names[("mention_type_ids", "system:knowledge_base")] == "knowledge_base"
    imported_names = {(ref["kind"], ref["id"]): ref["name"] for ref in readback.json()["references"]}
    assert imported_names[("tool_ids", tools[1])] == tool_names[tools[1]]
    assert imported_names[("sub_agent_ids", destination_child["id"])] == destination_child["name"]
    assert imported_id != source["id"]

    private_owner = {"provider": "test", "scope_type": "hq", "scope_id": "private-owner"}
    for table, column, resource_id in (
        ("skills", "id", skill_id_for("skill-authoring")),
        ("artifacts", "id", artifact_id_for("draft_skill")),
        ("prompt_blocks", "name", blocks[0]),
    ):
        async with db.async_session_factory() as session:
            await session.execute(
                text(f"UPDATE {table} SET owner_scope=CAST(:owner AS jsonb) WHERE {column}::text=:id"),
                {"owner": json.dumps(private_owner), "id": resource_id},
            )
            await session.commit()
        try:
            denied = await client.get(f"/api/v1/agents/{source['id']}/export")
            assert (denied.status_code, denied.json()["code"]) == (403, "agent_catalog_denied"), denied.text
            assert "references" not in denied.json()
            if table != "prompt_blocks":
                bad = deepcopy(payload)
                bad["name"] = "ScopedImportDenied" + uuid4().hex
                denied = await client.post("/api/v1/agents/import", json=bad)
                assert (denied.status_code, denied.json()["code"]) == (403, "agent_catalog_denied"), denied.text
                async with db.async_session_factory() as session:
                    assert (
                        await session.execute(
                            text("SELECT count(*) FROM agents WHERE name=:name"), {"name": bad["name"]}
                        )
                    ).scalar_one() == 0
        finally:
            async with db.async_session_factory() as session:
                await session.execute(
                    text(f"UPDATE {table} SET owner_scope=NULL WHERE {column}::text=:id"), {"id": resource_id}
                )
                await session.commit()
    private_kb_id = str(uuid4())
    async with db.async_session_factory() as session:
        await session.execute(
            text("""
            INSERT INTO knowledge_bases (id,name,description,config,is_public,created_by_user_id,
                                         owner_provider,owner_scope_type,owner_scope_id,published_at)
            SELECT CAST(:private_id AS uuid),'Private reference KB','Scoped metadata',config,true,created_by_user_id,
                   'test','hq','private-owner',now() FROM knowledge_bases WHERE id::text=:public_id
        """),
            {"private_id": private_kb_id, "public_id": kb.id},
        )
        await session.execute(
            text(
                "INSERT INTO agent_knowledge_bases (agent_id,knowledge_base_id,archived_at) VALUES "
                "(:agent_id,CAST(:kb_id AS uuid),NULL)"
            ),
            {"agent_id": source["id"], "kb_id": private_kb_id},
        )
        await session.commit()
    try:
        denied = await client.get(f"/api/v1/agents/{source['id']}/export")
        assert (denied.status_code, denied.json()["code"]) == (403, "agent_export_scope_denied"), denied.text
        assert "Private reference KB" not in denied.text
    finally:
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "DELETE FROM agent_knowledge_bases WHERE agent_id=:agent_id "
                    "AND knowledge_base_id=CAST(:kb_id AS uuid)"
                ),
                {"agent_id": source["id"], "kb_id": private_kb_id},
            )
            await session.commit()

    for malformed in ("missing", "duplicate"):
        bad = deepcopy(payload)
        bad["name"] = "InvalidReferenceIndex" + uuid4().hex
        if malformed == "missing":
            bad["document"]["references"].pop()
        else:
            bad["document"]["references"].append(bad["document"]["references"][0])
        rejected = await client.post("/api/v1/agents/import", json=bad)
        assert rejected.status_code == 422, rejected.text

    bad = deepcopy(payload)
    bad["name"] = "InvalidApprovalFlag" + uuid4().hex
    bad["document"]["configuration"]["tool_assignment_overrides"][tools[0]] = {"require_approval": "false"}
    rejected = await client.post("/api/v1/agents/import", json=bad)
    assert rejected.status_code == 422, rejected.text

    bad = deepcopy(payload)
    bad["name"] = "Incomplete" + uuid4().hex
    bad["bindings"]["tool_ids"] = {}
    rejected = await client.post("/api/v1/agents/import", json=bad)
    assert rejected.status_code == 422
    # This error occurs after the agent and assignments have been flushed; none may survive rollback.
    bad = deepcopy(payload)
    bad["name"] = "RolledBack" + uuid4().hex
    bad["bindings"]["prompt_block_ids"][blocks[0]] = "missing_portable_prompt"
    rejected = await client.post("/api/v1/agents/import", json=bad)
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["code"] == "agent_invalid"
    async with db.async_session_factory() as session:
        assert (
            await session.execute(text("SELECT count(*) FROM agents WHERE name=:name"), {"name": bad["name"]})
        ).scalar_one() == 0
    bad = deepcopy(payload)
    bad["name"] = "Cycle" + uuid4().hex
    bad["bindings"]["parent_ids"][source_parent["id"]] = destination_child["id"]
    rejected = await client.post("/api/v1/agents/import", json=bad)
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["code"] == "agent_conflict"
    bad = deepcopy(payload)
    bad["name"] = "MissingChipTarget" + uuid4().hex
    bad["bindings"]["prompt_chip_agent_names"][source_child["name"]] = "MissingDestinationAgent"
    rejected = await client.post("/api/v1/agents/import", json=bad)
    assert (rejected.status_code, rejected.json()["code"]) == (422, "agent_invalid")
    bad = deepcopy(payload)
    bad["name"] = "RequirementsChanged" + uuid4().hex
    required = next(
        key
        for key in bad["bindings"]["required_tool_ids"]
        if key not in document["configuration"]["prior_disabled_tool_ids"]
    )
    bad["bindings"]["required_tool_ids"][required] = str(uuid4())
    rejected = await client.post("/api/v1/agents/import", json=bad)
    assert (rejected.status_code, rejected.json()["code"]) == (409, "agent_conflict"), rejected.text
    async with db.async_session_factory() as session:
        assert (
            await session.execute(text("SELECT count(*) FROM agents WHERE name=:name"), {"name": bad["name"]})
        ).scalar_one() == 0
    # Omitting a dependency from a modified document cannot quietly accept an extra destination capability.
    bad = deepcopy(payload)
    bad["name"] = "UndeclaredDependency" + uuid4().hex
    bad["document"]["configuration"]["required_tool_ids"].remove(required)
    bad["document"]["references"] = [
        ref for ref in bad["document"]["references"] if (ref["kind"], ref["id"]) != ("required_tool_ids", required)
    ]
    del bad["document"]["configuration"]["tool_assignment_overrides"][required]
    del bad["bindings"]["required_tool_ids"][required]
    rejected = await client.post("/api/v1/agents/import", json=bad)
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["code"] == "agent_conflict"
    actor[0] = authenticated_principal_fixture(
        user_id=canonical_test_user_id("portable-member"), tenant_name=owner.tenant_name
    )
    denied = await client.get(f"/api/v1/agents/{source['id']}/export")
    assert denied.status_code == 403
    denied = await client.post("/api/v1/agents/import", json=payload)
    assert denied.status_code == 403
    actor[0] = owner
    secret = await client.patch(
        f"/api/v1/agents/{source['id']}", json={"additional_context": {"api_key": "never-export-this"}}
    )
    assert secret.status_code == 200, secret.text
    rejected = await client.get(f"/api/v1/agents/{source['id']}/export")
    assert rejected.status_code == 409
    assert rejected.json()["code"] == "agent_export_unsupported"
    assert "never-export-this" not in rejected.text
    guarded = await _create(client, guardrail_ids=[PII_GUARDRAIL_ID])
    rejected = await client.get(f"/api/v1/agents/{guarded['id']}/export")
    assert (rejected.status_code, rejected.json()["code"]) == (409, "agent_export_unsupported")
    assert rejected.json()["message"] == "Configured guardrail instances cannot be ported faithfully."
    async with db.async_session_factory() as session:
        main = (await session.execute(text("SELECT id FROM agents WHERE name='MainAgent'"))).scalar_one()
    rejected = await client.get(f"/api/v1/agents/{main}/export")
    assert (rejected.status_code, rejected.json()["code"]) == (409, "agent_export_unsupported")
    disabled = await client.patch(f"/api/v1/agents/{source_child['id']}", json={"available": False})
    assert disabled.status_code == 200, disabled.text
    disabled_source = await _create(client, available=False)
    disabled_document = await client.get(f"/api/v1/agents/{disabled_source['id']}/export")
    assert disabled_document.status_code == 200, disabled_document.text
    assert disabled_document.json()["configuration"]["available"] is False
    disabled_copy = await client.post(
        "/api/v1/agents/import",
        json={
            "name": "DisabledCopy" + uuid4().hex,
            "document": disabled_document.json(),
            "bindings": _identity_bindings(disabled_document.json()["configuration"]),
        },
    )
    assert disabled_copy.status_code == 201, disabled_copy.text
    assert disabled_copy.json()["available"] is False


async def test_agent_import_crosses_tenants_only_with_destination_bindings(portable_api, disposable_processing_tenant):
    client, owner, actor, _db = portable_api

    async def tool():
        return await ToolService.create_tool(
            is_public=True,
            user_id=owner.user_id,
            name="portable_tenant_" + uuid4().hex,
            description="Local binding",
            function_code="export function local() { return 0; }",
            auth="service",
            sandbox_mode="sugarbun",
            export_name="local",
            param_names=[],
            args_schema={"type": "object", "properties": {}, "additionalProperties": False},
        )

    source_tool = await tool()
    source = await _create(client, tool_ids=[source_tool.id])
    document = (await client.get(f"/api/v1/agents/{source['id']}/export")).json()
    bindings = _identity_bindings(document["configuration"])
    async with tenant_context(disposable_processing_tenant):
        actor[0] = owner.model_copy(update={"tenant_name": disposable_processing_tenant})
        db = await get_database()
        await bootstrap_tenant(db)
        missing = await client.get(f"/api/v1/agents/{source['id']}/export")
        assert (missing.status_code, missing.json()["code"]) == (404, "agent_not_found")
        payload = {"document": document, "bindings": bindings, "name": "CrossTenant" + uuid4().hex}
        rejected = await client.post("/api/v1/agents/import", json=payload)
        assert (rejected.status_code, rejected.json()["code"]) == (422, "agent_invalid")
        destination_tool = await tool()
        payload["bindings"]["tool_ids"][source_tool.id] = destination_tool.id
        async with db.async_session_factory() as session:
            destination_tools = dict((await session.execute(text("SELECT name, id::text FROM tools"))).all())
        payload["bindings"]["required_tool_ids"] = {
            ref["id"]: destination_tools[ref["name"]]
            for ref in document["references"]
            if ref["kind"] == "required_tool_ids"
        }
        accepted = await client.post("/api/v1/agents/import", json=payload)
        assert accepted.status_code == 201, accepted.text
        readback = await client.get(f"/api/v1/agents/{accepted.json()['id']}/export")
        assert readback.status_code == 200, readback.text
        assert readback.json()["configuration"]["tool_ids"] == [destination_tool.id]
        assert source_tool.id not in readback.text
    actor[0] = owner


async def test_import_retains_prior_disabled_choice_when_public_requirement_is_removed(portable_api):
    client, owner, _actor, db = portable_api
    source = await _create(client)
    kb = make_knowledge_base(
        name="Portable policy KB", tenant=owner.tenant_name, is_public=True, created_by_user_id=owner.user_id
    )
    await kb.save_to_database()
    async with db.async_session_factory() as session:
        tool_id = (await session.execute(text("SELECT id::text FROM tools WHERE name='read_kb_document'"))).scalar_one()
    disabled = await client.delete(f"/api/v1/agents/{source['id']}/tools/{tool_id}")
    assert disabled.status_code == 204, disabled.text
    required = await client.put(f"/api/v1/agents/{source['id']}/knowledge-bases/{kb.id}")
    assert required.status_code == 200, required.text
    exported = await client.get(f"/api/v1/agents/{source['id']}/export")
    assert exported.status_code == 200, exported.text
    document = exported.json()
    prior = document["configuration"]["prior_disabled_tool_ids"]
    assert tool_id in prior
    imported = await client.post(
        "/api/v1/agents/import",
        json={
            "name": "RetainedPolicy" + uuid4().hex,
            "document": document,
            "bindings": _identity_bindings(document["configuration"]),
        },
    )
    assert imported.status_code == 201, imported.text
    imported_id = imported.json()["id"]
    reexported = await client.get(f"/api/v1/agents/{imported_id}/export")
    assert reexported.status_code == 200, reexported.text
    assert reexported.json()["configuration"]["prior_disabled_tool_ids"] == prior
    removed = await client.delete(f"/api/v1/agents/{imported_id}/knowledge-bases/{kb.id}")
    assert removed.status_code == 204, removed.text
    async with db.async_session_factory() as session:
        decision = (
            await session.execute(
                text("""
            SELECT (archived_at IS NULL) AS is_active, assignment_source, config ? '_user_disabled_before_requirement'
            FROM agent_tools WHERE agent_id=:id AND tool_id::text=:tool_id
        """),
                {"id": imported_id, "tool_id": tool_id},
            )
        ).one()
    assert tuple(decision) == (False, "user", False)
    final = await client.get(f"/api/v1/agents/{imported_id}/export")
    assert final.status_code == 200, final.text
    assert tool_id not in final.json()["configuration"]["required_tool_ids"]


@pytest.mark.usefixtures("block_external_provider_http")
async def test_authored_thinking_history_survives_save_reload_and_native_chat(
    portable_api,
    fake_lab_provider,  # noqa: F811
    monkeypatch,
):
    from agentflow_core.conversation_management.conversation_service import ConversationService

    client, owner, _actor, db = portable_api
    monkeypatch.setenv("ANTHROPIC_API_KEY", "local-context-policy-key")
    policy = {
        "model": "anthropic/claude-sonnet-4-6",
        "thinking_history": 2,
        "reasoning": {"mode": "effort", "effort": "low"},
    }
    source = await _create(client, llm_config=policy)
    detail = await client.get(f"/api/v1/agents/{source['id']}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["llm_config"] == policy
    exported = await client.get(f"/api/v1/agents/{source['id']}/export")
    assert exported.status_code == 200, exported.text
    assert exported.json()["configuration"]["llm_config"] == policy
    for invalid in (0, True, 1.5, "2"):
        refused = await client.patch(
            f"/api/v1/agents/{source['id']}", json={"llm_config": {"thinking_history": invalid}}
        )
        assert refused.status_code == 422, refused.text
    refused = await client.patch(f"/api/v1/agents/{source['id']}", json={"llm_config": {"model": "openai/gpt-5.4"}})
    assert refused.status_code == 422, refused.text
    document = exported.json()
    imported = await client.post(
        "/api/v1/agents/import",
        json={
            "name": "ThinkingImported" + uuid4().hex,
            "document": document,
            "bindings": _identity_bindings(document["configuration"]),
        },
    )
    assert imported.status_code == 201, imported.text
    source = imported.json()
    assert source["llm_config"] == policy
    conversation = await ConversationService.create_conversation(
        owner_user_id=owner.user_id, title="Thinking policy", agent_id=source["id"]
    )
    captured = []

    def transport(request):
        body = json.loads(request.content)
        captured.append(body)
        assert request.headers["anthropic-beta"] == "context-management-2025-06-27"
        assert body["context_management"] == {
            "edits": [{"type": "clear_thinking_20251015", "keep": {"type": "thinking_turns", "value": 2}}]
        }
        events = [
            {
                "type": "message_start",
                "message": {
                    "id": "msg_policy",
                    "model": body["model"],
                    "usage": {"input_tokens": 10, "output_tokens": 0},
                },
            },
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "Retained reasoning"},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "exact-policy-signature"},
            },
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Policy answer."}},
            {"type": "content_block_stop", "index": 1},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}},
            {"type": "message_stop"},
        ]
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text="".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events),
        )

    async with AsyncClient(transport=httpx.MockTransport(transport)) as provider:
        monkeypatch.setattr("agentflow_core.llm.providers.chat.get_shared_http_client", lambda: provider)
        for message in ("Start reasoning", "Continue reasoning"):
            response = await client.post(
                f"/api/v1/agents/{source['id']}/chat",
                json={
                    "message": message,
                    "message_id": str(uuid4()),
                    "conversation_id": conversation.id,
                    "stream": True,
                },
            )
            assert response.status_code == 200, response.text
            assert "Policy answer." in response.text, response.text
    assert len(captured) == 2
    previous = next(message for message in captured[1]["messages"] if message["role"] == "assistant")
    expected = {"type": "thinking", "thinking": "Retained reasoning", "signature": "exact-policy-signature"}
    assert previous["content"][0] == expected
    parts = await ConversationService.get_conversation_parts(conversation.id)
    assert any(
        expected in (part.extra_metadata or {}).get("reasoning_artifact", {}).get("thinking_blocks", [])
        for part in parts
    )
    assert fake_lab_provider == []
    await ConversationStore(db).delete_conversation(conversation.id)
    cleared = await client.patch(
        f"/api/v1/agents/{source['id']}",
        json={
            "llm_config": {"model": "openai/gpt-5.4", "thinking_history": None, "reasoning": None},
        },
    )
    assert cleared.status_code == 200, cleared.text
    assert "thinking_history" not in cleared.json()["llm_config"]
