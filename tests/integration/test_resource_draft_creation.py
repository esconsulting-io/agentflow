"""Reviewed resources create once; stale, discarded and inaccessible drafts write nothing.

Real HTTP, PostgreSQL resource transactions, review markers and KB jobs. Only provider probes,
DNS and object storage are replaced. Removing the transactional finish must fail the rollback/retry assertions.
"""

import asyncio
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text

from agentflow_core.agents import resource_drafts
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints.resource_drafts import router
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.artifacts.artifact_review_markers import review_marker_id
from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.bootstrap.tenant_tools import tenant_tools
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import ArtifactInstance, Attachment, ConversationMarker
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture
from tests.fixtures.tenant_model_policy import use_platform_provider_keys
from tests.integration.test_kb_source_creation import pipeline as pipeline

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize(
    "kind,source_type",
    [("agent", None), ("guardrail", None), ("knowledge_base", "website"), ("knowledge_base", "files")],
)
async def test_reviewed_creation_is_atomic_and_concurrent_retries_share_a_receipt(
    processing_tenant, pipeline, monkeypatch, kind, source_type
):
    from agentflow_core.app.endpoints.knowledge_bases import create_from_url
    from agentflow_core.attachments import ingestion
    from agentflow_core.guardrails import catalog

    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
    monkeypatch.setattr(catalog, "probe_guardrail_model", AsyncMock())
    monkeypatch.setattr(create_from_url, "assert_url_fetch_allowed", AsyncMock(side_effect=lambda url: url))
    monkeypatch.setattr(ingestion, "get_s3_service", lambda _tenant: pipeline.storage)
    principal = authenticated_principal_fixture(
        user_id="draft-author", tenant_name=processing_tenant, token_scopes=("agentflow:admin",)
    )
    set_full_context_fixture(None, processing_tenant, principal.user_id, auth_principal=principal, is_tenant_admin=True)
    conversation = await ConversationService.create_conversation(owner_user_id=principal.user_id)
    suffix = uuid4().hex[:12]
    name = f"Reviewed{suffix}"
    definitions = {
        "agent": {
            "name": name,
            "description": "Review evidence.",
            "tool_ids": [],
            "skill_ids": [],
            "artifact_type_ids": [],
            "knowledge_base_ids": [],
            "prompt_block_ids": [],
            "parent_ids": [],
        },
        "guardrail": {
            "name": name,
            "description": "Review evidence.",
            "policy": "Reject unsupported claims.",
            "model": "openai/gpt-5.4-mini",
            "stage": "response",
            "execution_mode": "blocking",
            "replacement_message": "Please provide evidence.",
        },
        "knowledge_base": {
            "name": name,
            "description": "Published evidence.",
            "source": {
                "type": "website",
                "url": "https://example.com/docs",
                "max_crawl_depth": 0,
                "max_crawl_pages": 1,
            },
        },
    }
    db = await get_database()
    from agentflow_core.agent_catalog import shared_registry
    from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
    from agentflow_core.tools.discovery import import_tool_modules

    import_tool_modules()
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry(cache_enabled=False))
    await tenant_tools.sync_system_tools_to_db(db)
    definition = definitions[kind]
    if source_type == "files":
        file_id = str(uuid4())
        object_key = f"attachments/{file_id}/evidence.txt"
        original = b"Published evidence from the uploaded original."
        pipeline.stored[object_key] = original
        async with db.async_session_factory() as session:
            session.add(
                Attachment(
                    id=file_id,
                    conversation_id=conversation.id,
                    filename="evidence.txt",
                    file_type="txt",
                    file_size=len(original),
                    content_type="text/plain",
                    extra_metadata={"s3_key": object_key, "uploaded_by_user_id": principal.user_id},
                )
            )
            await session.commit()
        definition["source"] = {"type": "files", "file_ids": [file_id]}
    content = {"definition": definition}
    draft_id = f"art_{uuid4().hex}"
    marker_id = review_marker_id(conversation.id, draft_id)
    async with db.async_session_factory() as session:
        session.add(
            ArtifactInstance(
                id=draft_id, conversation_id=conversation.id, artifact_type=f"draft_{kind}", content=content, state={}
            )
        )
        session.add(
            ConversationMarker(
                id=marker_id,
                conversation_id=conversation.id,
                kind="needs_review",
                state="active",
                source_type="artifact",
                source_id=draft_id,
            )
        )
        await session.commit()
    app = FastAPI()
    app.include_router(router)
    app.add_exception_handler(ApiError, api_error_handler)
    app.dependency_overrides[get_current_user] = lambda: principal
    path = f"/{'knowledge-bases' if kind == 'knowledge_base' else kind + 's'}/from-draft"
    payload = {"draft_id": draft_id, "expected_content_hash": canonical_json_hash(content)}
    table = {"agent": "agents", "guardrail": "guardrails", "knowledge_base": "knowledge_bases"}[kind]
    name_column = "label" if kind == "guardrail" else "name"

    async def assert_uncreated():
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(text(f"SELECT count(*) FROM {table} WHERE {name_column}=:name"), {"name": name})
                == 0
            )
            assert not (await session.get(ArtifactInstance, draft_id)).state.get("created")
            assert (await session.get(ConversationMarker, marker_id)).state == "active"

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        stale = await client.post(path, json={**payload, "expected_content_hash": "0" * 64})
        assert stale.status_code == 409, stale.text
        assert stale.json()["code"] == "catalog_draft_conflict"
        await assert_uncreated()

        async with db.async_session_factory() as session:
            draft = await session.get(ArtifactInstance, draft_id)
            draft.state = {"discarded": True}
            await session.commit()
        discarded = await client.post(path, json=payload)
        assert discarded.status_code == 409, discarded.text
        assert discarded.json()["code"] == "catalog_draft_conflict"
        await assert_uncreated()
        async with db.async_session_factory() as session:
            draft = await session.get(ArtifactInstance, draft_id)
            draft.state = {}
            await session.commit()

        if source_type == "files":
            missing_source = {"definition": {**definition, "source": {"type": "files", "file_ids": [str(uuid4())]}}}
            async with db.async_session_factory() as session:
                draft = await session.get(ArtifactInstance, draft_id)
                draft.content = missing_source
                await session.commit()
            missing = await client.post(
                path, json={**payload, "expected_content_hash": canonical_json_hash(missing_source)}
            )
            assert missing.status_code == 404, missing.text
            await assert_uncreated()
            async with db.async_session_factory() as session:
                draft = await session.get(ArtifactInstance, draft_id)
                draft.content = content
                await session.commit()

        if kind == "agent":
            invalid_content = {"definition": {**definition, "unsupported": True}}
            async with db.async_session_factory() as session:
                draft = await session.get(ArtifactInstance, draft_id)
                draft.content = invalid_content
                await session.commit()
            invalid = await client.post(
                path, json={**payload, "expected_content_hash": canonical_json_hash(invalid_content)}
            )
            assert invalid.status_code == 422, invalid.text
            assert invalid.json()["code"] == "catalog_draft_invalid"
            assert invalid.json()["details"] == {
                "errors": [{"path": "unsupported", "message": "Extra inputs are not permitted"}]
            }
            await assert_uncreated()
            async with db.async_session_factory() as session:
                draft = await session.get(ArtifactInstance, draft_id)
                draft.content = content
                await session.commit()

        member = principal.model_copy(update={"token_scopes": ()})
        app.dependency_overrides[get_current_user] = lambda: member
        forbidden = await client.post(path, json=payload)
        assert forbidden.status_code == 403, forbidden.text
        await assert_uncreated()
        app.dependency_overrides[get_current_user] = lambda: principal

        finish = resource_drafts.ResourceDraftCreation.finish
        monkeypatch.setattr(
            resource_drafts.ResourceDraftCreation,
            "finish",
            AsyncMock(side_effect=RuntimeError("Injected receipt failure")),
        )
        failed = await client.post(path, json=payload)
        assert failed.status_code == 500, failed.text
        await assert_uncreated()
        monkeypatch.setattr(resource_drafts.ResourceDraftCreation, "finish", finish)

        first, second = await asyncio.gather(client.post(path, json=payload), client.post(path, json=payload))
        if source_type == "files":
            # Files must commit an inactive row before uploading originals. A racing request can observe
            # that reservation before the job/receipt commit; its supported response is an exact conflict.
            assert 201 in (first.status_code, second.status_code), (first.text, second.text)
            for response in (first, second):
                assert response.status_code in {201, 409}, response.text
                if response.status_code == 409:
                    assert response.json()["code"] == "catalog_draft_conflict"
            receipt = next(response.json() for response in (first, second) if response.status_code == 201)
        else:
            assert first.status_code == second.status_code == 201, (first.text, second.text)
            assert first.json() == second.json()
            receipt = first.json()
        assert receipt["resource_type"] == kind
        assert bool(receipt["job_id"]) == (kind == "knowledge_base")
        retry = await client.post(path, json=payload)
        assert retry.status_code == 201
        assert retry.json() == receipt
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(text(f"SELECT count(*) FROM {table} WHERE {name_column}=:name"), {"name": name}) == 1
        )
        draft = await session.get(ArtifactInstance, draft_id)
        assert draft.state["created"] is True
        assert draft.state[f"{kind}_id"] == receipt["resource_id"]
        assert (await session.get(ConversationMarker, marker_id)).state == "resolved"
        origin = (
            await session.execute(
                text(
                    "SELECT surface, conversation_id, draft_artifact_id FROM catalog_origin_receipts "
                    "WHERE resource_kind=:kind AND resource_id=:id"
                ),
                {"kind": kind, "id": receipt["resource_id"]},
            )
        ).one()
        assert tuple(origin) == ("chat_draft", conversation.id, draft_id)
        if kind == "knowledge_base":
            assert draft.state["job_id"] == receipt["job_id"]
            assert (
                await session.scalar(
                    text("SELECT count(*) FROM batch_jobs WHERE metadata->'config'->>'kb_id'=:id"),
                    {"id": receipt["resource_id"]},
                )
                == 1
            )
    if source_type == "files":
        from agentflow_core.knowledge.source_files import read_source_file_page

        page = await read_source_file_page(kb_id=UUID(receipt["resource_id"]))
        [source] = page.sources
        assert source.original_filename == "evidence.txt"
        assert pipeline.stored[source.object_key] == original
