"""Catalog saves, review state and audit evidence commit together and retry safely."""

import asyncio
from uuid import UUID, uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import catalog_origins, skills, tools
from agentflow_core.app.endpoints.catalog_scope import get_catalog_inspection_principal
from agentflow_core.artifacts.artifact_review_markers import review_marker_id
from agentflow_core.artifacts.artifact_service import (
    ArtifactService,
    ArtifactStatePermissionError,
    artifact_creator_part_id,
)
from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.audit import catalog_audit_service
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.migration_models import (
    Agent,
    ArtifactInstance,
    ConversationMarker,
    ConversationPart,
)
from agentflow_core.llm.billing.llm_usage_writer import insert_llm_usage_event_in_session
from agentflow_core.llm.billing.pricing import apply_provider_reported_total_cost
from agentflow_core.tools.discovery import import_tool_modules
from agentflow_core.usage_contracts.llm_usage_outbox import LlmUsageOutboxPayload
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]


@pytest.mark.parametrize("kind", ["skill", "tool"])
async def test_finalize_rolls_back_all_writes_then_concurrent_retries_share_one_catalog_id(monkeypatch, kind):
    tenant = get_current_tenant()
    principal = authenticated_principal_fixture(
        user_id="catalog-author", tenant_name=tenant, token_scopes=("agentflow:admin",)
    )
    set_full_context_fixture(None, tenant, principal.user_id, auth_principal=principal, is_tenant_admin=True)
    conversation = await ConversationService.create_conversation(owner_user_id=principal.user_id)
    suffix = uuid4().hex[:10]
    name = f"catalog_{suffix}" if kind == "tool" else f"catalog-{suffix}"
    content = (
        {
            "name": name,
            "description": "A reviewed fixture",
            "body": "# Instructions\nUse evidence.",
            "tags": [],
            "required_tools": [],
            "required_artifacts": [],
            "required_skills": [],
            "frontmatter": {},
            "files": {},
        }
        if kind == "skill"
        else {
            "name": name,
            "description": "A reviewed fixture",
            "function_code": f"export function {name}(value) {{ return value; }}",
            "args_schema": {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]},
            "approval_required": True,
            "export_name": name,
            "tags": [],
            "group": None,
        }
    )
    db = await get_database()
    import_tool_modules()
    await tools.tenant_tools.sync_system_tools_to_db(db)
    agent_id, draft_id = f"catalog-agent-{suffix}", f"art_{suffix}"
    call_id, part_id = f"call-{suffix}", f"part-{suffix}"
    models = ["openai/gpt-5.4-mini"] if kind == "tool" else ["openai/gpt-5.4-mini", "anthropic/claude-sonnet-4-6"]
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=f"Catalog{suffix}"))
        session.add(
            ConversationPart(
                id=part_id,
                conversation_id=conversation.id,
                call_id=call_id,
                part_type="agent_text",
                seq=1,
                content="Private authoring conversation",
            )
        )
        for model in models:
            breakdown = {"pricing_basis": {"provider": "fixture", "model_name": model}}
            apply_provider_reported_total_cost(breakdown, total_cost_usd=0, source="fixture_receipt")
            charge = breakdown["execution_charge"].to_payload()
            event = LlmUsageOutboxPayload.decode(
                {
                    "usage_event_key": str(uuid4()),
                    "tenant_name": tenant,
                    "principal_type": "human",
                    "user_id": principal.user_id,
                    "conversation_id": conversation.id,
                    "call_id": call_id,
                    "provider": "fixture",
                    "model_name": model,
                    "pricing_version": "fixture",
                    "success": True,
                    "accounting_contract_version": 1,
                    "total_cost_usd": 0,
                    "billable_line_items": charge["lines"],
                    "charge_source": charge["source"],
                    "charge_currency": charge["currency"],
                    "charge_digest": charge["digest"],
                    "charge_source_reference": charge["source_reference"],
                    "billing_scope_id": "fixture-scope",
                    "credential_version_id": "fixture-credential-version",
                }
            )
            await insert_llm_usage_event_in_session(session, event)
        session.add(
            ArtifactInstance(
                id=draft_id,
                conversation_id=conversation.id,
                artifact_type=f"draft_{kind}",
                content=content,
                state={},
                created_by_part_id=artifact_creator_part_id(call_id),
            )
        )
        session.add(
            ConversationMarker(
                id=review_marker_id(conversation.id, draft_id),
                conversation_id=conversation.id,
                kind="needs_review",
                state="active",
                source_type="artifact",
                source_id=draft_id,
            )
        )
        await session.commit()
    module = tools if kind == "tool" else skills
    app = FastAPI()
    app.include_router(module.router)
    app.include_router(catalog_origins.router)
    app.dependency_overrides[get_catalog_inspection_principal] = lambda: principal
    app.add_exception_handler(ApiError, api_error_handler)
    app.dependency_overrides[module.get_current_user] = lambda: principal
    payload = {"draft_id": draft_id, "agent_ids": [agent_id]}
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        if kind == "tool":
            review = await client.post("/tools/validate", json=content)
            assert review.status_code == 200, review.text
            payload["permission_review_fingerprint"] = review.json()["permissions"]["fingerprint"]
        else:
            payload["expected_content_hash"] = canonical_json_hash(content)
        path = f"/{kind}s/from-draft"
        if kind == "skill":
            stale = await client.post(path, json={**payload, "expected_content_hash": "0" * 64})
            assert stale.status_code == 409, stale.text
            assert stale.json()["code"] == "catalog_draft_conflict"
            async with db.async_session_factory() as session:
                assert await session.scalar(text("SELECT count(*) FROM skills WHERE name=:name"), {"name": name}) == 0
                assert not (await session.get(ArtifactInstance, draft_id)).state.get("created")
                assert (
                    await session.get(ConversationMarker, review_marker_id(conversation.id, draft_id))
                ).state == "active"
        for target, operation in (
            (module, "mark_catalog_draft_created"),
            (module, "record_catalog_mutation"),
            (catalog_audit_service, "record_catalog_origin"),
        ):
            real_operation = getattr(target, operation)

            async def unavailable(*args, **kwargs):
                raise RuntimeError("Injected finalize failure")

            monkeypatch.setattr(target, operation, unavailable)
            failed = await client.post(path, json=payload)
            assert failed.status_code == 500, failed.text
            async with db.async_session_factory() as session:
                assert await session.scalar(text(f"SELECT count(*) FROM {kind}s WHERE name=:name"), {"name": name}) == 0
                draft = await session.get(ArtifactInstance, draft_id)
                assert not draft.state.get("created")
                marker = await session.get(ConversationMarker, review_marker_id(conversation.id, draft_id))
                assert marker.state == "active"
                assert (
                    await session.scalar(
                        text("SELECT count(*) FROM catalog_origin_receipts WHERE draft_artifact_id=:id"),
                        {"id": draft_id},
                    )
                    == 0
                )
                assert (
                    await session.scalar(
                        text("""SELECT count(*) FROM admin_audit_events
                    WHERE action=:action AND "after"->>'name'=:name"""),
                        {"action": f"{kind}.create", "name": name},
                    )
                    == 0
                )
            monkeypatch.setattr(target, operation, real_operation)
        first, second = await asyncio.gather(client.post(path, json=payload), client.post(path, json=payload))
        assert first.status_code == second.status_code == 201, (first.text, second.text)
        resource_id = first.json()["id"]
        assert second.json()["id"] == resource_id

        # A retry that read the draft before the winner committed passes the endpoint's saved-draft check and
        # only learns the draft is finalized under the draft lock. It must answer with the winner's resource
        # without reading it while the lock session is still open (QRY-2; the autouse detector fails the test).
        async def read_before_commit(*args, **kwargs):
            return None

        monkeypatch.setattr(module, "assign_saved_catalog_draft", read_before_commit)
        late = await client.post(path, json=payload)
        assert late.status_code == 201, late.text
        assert late.json()["id"] == resource_id
    async with db.async_session_factory() as session:
        assert await session.scalar(text(f"SELECT count(*) FROM {kind}s WHERE name=:name"), {"name": name}) == 1
        draft = await session.get(ArtifactInstance, draft_id)
        assert draft.state["created"] is True
        marker = await session.get(ConversationMarker, review_marker_id(conversation.id, draft_id))
        assert marker.state == "resolved"
        assert draft.state[f"{kind}_id"] == resource_id
        assert draft.state["assigned"] is True
        assert (
            await session.scalar(
                text(f"SELECT count(*) FROM agent_{kind}s WHERE {kind}_id=:id AND agent_id=:agent"),
                {"id": UUID(resource_id), "agent": agent_id},
            )
            == 1
        )
        events = (
            await session.execute(
                text('SELECT action, "after" FROM admin_audit_events WHERE resource_id=:id'), {"id": resource_id}
            )
        ).all()
        assert len([event for event in events if event.action == f"{kind}.create"]) == 1
        assert all("function_code" not in event.after and "body" not in event.after for event in events)
    with pytest.raises(ArtifactStatePermissionError):
        await ArtifactService.update_artifact_state_for_user(draft_id, {"created": False}, principal.user_id)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        origin_path = f"/catalog/{kind}/{resource_id}/origin"
        response = await client.get(origin_path)
        assert response.status_code == 200, response.text
        origin = response.json()
        assert origin["surface"] == "chat_draft"
        assert origin["conversation_id"] == conversation.id
        assert origin["draft_artifact_id"] == draft_id
        assert origin["source_part_id"] == part_id
        assert origin["source_call_id"] == call_id
        assert origin["can_open_conversation"] is True
        assert origin["model_name"] == (models[0] if len(models) == 1 else None)
        assert origin["model_evidence"] == (
            "single_source_call_model" if len(models) == 1 else "multiple_source_call_models"
        )
        assert "Private authoring conversation" not in response.text
        assert "function_code" not in response.text and "Instructions" not in response.text
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    text("SELECT count(*) FROM catalog_origin_receipts WHERE resource_kind=:kind AND resource_id=:id"),
                    {"kind": kind, "id": resource_id},
                )
                == 1
            )
        reader = authenticated_principal_fixture(user_id="catalog-origin-reader", tenant_name=tenant)
        app.dependency_overrides[get_catalog_inspection_principal] = lambda: reader
        refused = await client.get(origin_path)
        assert refused.status_code == 403
        assert refused.json()["code"] == "catalog_origin_forbidden"
        app.dependency_overrides[get_catalog_inspection_principal] = lambda: principal
        assert await ConversationService.delete_conversation(conversation.id)
        retained = await client.get(origin_path)
        assert retained.status_code == 200
        assert retained.json()["can_open_conversation"] is False
        assert retained.json()["draft_artifact_id"] == draft_id
        if kind == "skill":
            async with db.async_session_factory() as session, session.begin():
                await session.execute(
                    text("UPDATE skills SET owner_scope=CAST(:owner AS jsonb) WHERE id=:id"),
                    {
                        "id": UUID(resource_id),
                        "owner": '{"provider":"fixture","scope_type":"account","scope_id":"private"}',
                    },
                )
            hidden = await client.get(origin_path)
            assert hidden.status_code == 404
            assert hidden.json()["code"] == "catalog_resource_not_found"
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                text("DELETE FROM catalog_origin_receipts WHERE resource_kind=:kind AND resource_id=:id"),
                {"kind": kind, "id": resource_id},
            )
        unknown = await client.get(origin_path)
        assert unknown.status_code == 404
        assert unknown.json()["code"] == (
            "catalog_origin_not_recorded" if kind == "tool" else "catalog_resource_not_found"
        )


@pytest.mark.parametrize("condition", ["inactive", "missing", "unconfigured", "schema_size", "required_then_optional"])
async def test_tool_integration_readiness_has_identical_preview_create_and_finalize_fields(condition):
    """Tenant readiness may change after review; every save rejects it without closing the draft or leaking to chat."""
    from sqlalchemy import event

    from agentflow_core.app.endpoints import tool_versions
    from agentflow_core.database.migration_models import CustomApiIntegrationModel
    from agentflow_core.tools.draft import validate_generated_tool_draft
    from agentflow_core.utils.datetime_utils import utc_now_aware

    tenant = get_current_tenant()
    principal = authenticated_principal_fixture(
        user_id="integration-tool-author", tenant_name=tenant, token_scopes=("agentflow:admin",)
    )
    set_full_context_fixture(None, tenant, principal.user_id, auth_principal=principal, is_tenant_admin=True)
    db = await get_database()
    conversation = await ConversationService.create_conversation(owner_user_id=principal.user_id)
    app = FastAPI()
    app.include_router(tools.router)
    app.include_router(tool_versions.router)
    app.add_exception_handler(ApiError, api_error_handler)
    app.dependency_overrides[tools.get_current_user] = lambda: principal
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        reads = []

        def observe(_conn, _cursor, statement, _parameters, _context, _many):
            reads.append(statement)

        suffix = uuid4().hex[:10]
        reference = f"review_{suffix}"
        name, draft_id, call_id = f"integration_{suffix}", f"art_{suffix}", f"call_{suffix}"
        dependency_doc = f"/** @integrationDependencies.{reference} required */"
        if condition == "required_then_optional":
            dependency_doc = (
                f"/**\n * @integrationDependencies.{reference} required\n"
                f" * @integrationDependencies.{reference} optional\n */"
            )
        content = {
            "name": name,
            "description": "A reviewed integration fixture",
            "function_code": (f"{dependency_doc}\nexport function {name}() {{ return 'fixture'; }}"),
            "args_schema": {"type": "object", "properties": {}},
            "approval_required": True,
            "export_name": name,
        }
        definition_id = uuid4()
        async with db.async_session_factory() as session, session.begin():
            session.add(
                CustomApiIntegrationModel(
                    id=definition_id,
                    slug=reference,
                    display_name="Private tenant fixture",
                    description="No request is made",
                    base_url="https://example.com",
                    auth_type="none",
                    created_by_user_id=principal.user_id,
                    updated_by_user_id=principal.user_id,
                )
            )
            session.add(
                ConversationPart(
                    id=f"part_{suffix}",
                    conversation_id=conversation.id,
                    call_id=call_id,
                    part_type="agent_text",
                    seq=1,
                    content="Private draft source",
                )
            )
            session.add(
                ArtifactInstance(
                    id=draft_id,
                    conversation_id=conversation.id,
                    artifact_type="draft_tool",
                    content=content,
                    state={},
                    created_by_part_id=artifact_creator_part_id(call_id),
                )
            )
        reviewed = await client.post("/tools/validate", json=content)
        assert reviewed.status_code == 200 and reviewed.json()["valid"] is True, reviewed.text
        fingerprint = reviewed.json()["permissions"]["fingerprint"]
        saved = None
        if condition == "inactive":
            saved_name = name + "_saved"
            saved_content = {
                **content,
                "name": saved_name,
                "export_name": saved_name,
                "function_code": content["function_code"].replace(f"function {name}(", f"function {saved_name}("),
            }
            saved_response = await client.post("/tools", json=saved_content)
            assert saved_response.status_code == 201, saved_response.text
            saved = saved_response.json()
            changed = await client.patch(
                f"/tools/{saved['id']}",
                json={"expected_revision": saved["revision"], "description": "Second reviewed description"},
            )
            assert changed.status_code == 200, changed.text
            saved = changed.json()
        async with db.async_session_factory() as session, session.begin():
            definition = await session.get(CustomApiIntegrationModel, definition_id)
            if condition in {"inactive", "missing"}:
                # One lifecycle state: an inactive integration is an archived one.
                definition.archived_at = utc_now_aware()
            elif condition in {"unconfigured", "required_then_optional"}:
                definition.auth_type = "bearer"
                definition.auth_header_name = "Authorization"
            else:
                # An editable, structurally valid draft can exceed the registration payload cap.
                content = {
                    **content,
                    "args_schema": {**content["args_schema"], "description": "x" * tools.TOOL_SCHEMA_MAX_BYTES},
                }
                draft = await session.get(ArtifactInstance, draft_id)
                draft.content = content
        # Ordinary chat performs declaration validation only. It cannot query private tenant readiness.
        member = authenticated_principal_fixture(user_id="ordinary-draft-author", tenant_name=tenant)
        set_full_context_fixture(None, tenant, member.user_id, auth_principal=member)
        reads.clear()
        event.listen(db.engine.sync_engine, "before_cursor_execute", observe)
        try:
            await asyncio.to_thread(validate_generated_tool_draft, content)
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", observe)
        assert reads == []
        set_full_context_fixture(None, tenant, principal.user_id, auth_principal=principal, is_tenant_admin=True)
        preview = await client.post("/tools/validate", json=content)
        assert preview.status_code == 200 and preview.json()["valid"] is False, preview.text
        (issue,) = preview.json()["errors"]
        assert issue["field"] == ("args_schema" if condition == "schema_size" else "integration_dependencies")
        created = await client.post("/tools", json=content)
        finalized = await client.post(
            "/tools/from-draft", json={"draft_id": draft_id, "permission_review_fingerprint": fingerprint}
        )
        assert created.status_code == 422, created.text
        saved_refusals = []
        if saved is not None:
            saved_refusals.append(
                await client.patch(
                    f"/tools/{saved['id']}",
                    json={"expected_revision": saved["revision"], "description": "Refused edit"},
                )
            )
            saved_refusals.append(
                await client.post(
                    f"/tools/{saved['id']}/versions/1/restore", json={"expected_revision": saved["revision"]}
                )
            )
        for response in (finalized,) if condition == "schema_size" else (created, finalized, *saved_refusals):
            assert response.status_code == 422, response.text
            assert response.json()["code"] == "tool_invalid"
            assert response.json()["details"] == {"field": issue["field"]}

            assert response.json()["message"] == issue["message"]
        async with db.async_session_factory() as session:
            if saved is not None:
                retained = (
                    await session.execute(
                        text(
                            "SELECT description,(extra_metadata->>'version')::int FROM tools WHERE id=CAST(:id AS uuid)"
                        ),
                        {"id": saved["id"]},
                    )
                ).one()
                assert tuple(retained) == ("Second reviewed description", saved["revision"])
            assert await session.scalar(text("SELECT count(*) FROM tools WHERE name=:name"), {"name": name}) == 0
            persisted = await session.get(ArtifactInstance, draft_id)
            assert not persisted.state.get("created", False)
        if condition == "required_then_optional":
            optional_name = name + "_optional"
            optional = {
                **content,
                "name": optional_name,
                "export_name": optional_name,
                "function_code": (
                    f"/** @integrationDependencies.{reference} optional */\n"
                    f"export function {optional_name}() {{ return 'fixture'; }}"
                ),
            }
            allowed = await client.post("/tools/validate", json=optional)
            assert allowed.status_code == 200 and allowed.json()["valid"] is True, allowed.text
            assert (await client.post("/tools", json=optional)).status_code == 201
