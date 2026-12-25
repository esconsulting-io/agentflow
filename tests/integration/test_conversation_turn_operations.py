"""Typed turn commands retain actual input, replacement and current authority."""

import json
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest
import sqlalchemy as sa

from agentflow_core import conversation_part_store
from agentflow_core.app import agent_chat_execution
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import execution
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.attachment_store import AttachmentStore
from agentflow_core.database.base import AttachmentData
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.utils.datetime_utils import utc_now_aware
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.test_failed_turn_retry import (  # noqa: F401
    _failed_turn,
    _runs,
    agent_registry,
    chat,
)

pytestmark = [pytest.mark.integration, pytest.mark.database]


def _app(principal):
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(execution.router, prefix="/api/v1")
    app.dependency_overrides[execution.get_current_principal] = lambda: principal
    return app


async def test_typed_turn_and_repeated_regeneration_keep_attachment_override_intent_and_selected_root(
    children,
    agent_registry,  # noqa: F811
    monkeypatch,
):
    from tests.integration.tools.background_children import MODEL

    harness = await children(lambda _call: ["The attachment says teal otter."])
    principal = authenticated_principal_fixture(user_id=harness.user_id, tenant_name=harness.tenant)
    db = await get_database()
    file_id = str(uuid4())
    await AttachmentStore(db).create_attachment(
        AttachmentData(
            id=file_id,
            conversation_id=harness.conversation_id,
            filename="evidence.txt",
            file_type="txt",
            file_size=10,
            uploaded_at=utc_now_aware(),
            metadata={"uploaded_by_user_id": harness.user_id},
        )
    )
    reads = []

    async def content(file_id, *, tenant, metadata):
        reads.append((file_id, tenant))
        return {"metadata": metadata, "content": {"text": "teal otter", "summary": "Evidence"}}

    monkeypatch.setattr("agentflow_core.file_inputs.user_content.get_attachment_content", content)
    captured = []
    start = agent_chat_execution.start_agent_chat

    async def capture(**kwargs):
        captured.append((kwargs["id"], kwargs["request"].model_dump(exclude_unset=True)))
        return await start(**kwargs)

    monkeypatch.setattr("agentflow_core.app.agent_chat_execution.start_agent_chat", capture)
    path = f"/api/v1/conversations/{harness.conversation_id}/turns"
    selected = harness.agent_ids["ResearchAgent"]
    original = "user_" + uuid4().hex
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(principal)), base_url="http://test") as client:
        response = await client.post(
            path,
            json={
                "message_id": original,
                "agent_id": selected,
                "content": {"message": "Read the evidence", "attachment_ids": [file_id]},
                "overrides": {"model": MODEL, "temperature": 0.0},
                "delivery": {"mode": "complete"},
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["run_status"] == "completed", response.text
        assert (await ConversationService.get_conversation(harness.conversation_id)).agent_id == selected
        [first] = await _runs(harness.conversation_id, original)
        assert first.extra_metadata["accepted_request"]["request_fields_set"] == [
            "attachment_ids",
            "message",
            "model",
            "temperature",
        ]
        private = await ConversationService.create_conversation(
            owner_user_id=canonical_test_user_id("private-evidence-owner"), agent_id=selected
        )
        try:
            async with get_async_session() as session, session.begin():
                await session.execute(
                    sa.text("UPDATE attachments SET conversation_id=:cid WHERE id=:id"),
                    {"cid": private.id, "id": file_id},
                )
            calls_before = len(harness.provider.calls)
            refused = await client.post(
                f"{path}/{original}/regenerate",
                json={
                    "message_id": "revoked-evidence",
                    "delivery": {"mode": "complete"},
                },
            )
            assert refused.status_code == 404, refused.text
            assert len(harness.provider.calls) == calls_before
            assert (await ConversationService.get_conversation_part(original)).replaced_at is None
        finally:
            async with get_async_session() as session, session.begin():
                await session.execute(
                    sa.text("UPDATE attachments SET conversation_id=:cid WHERE id=:id"),
                    {"cid": harness.conversation_id, "id": file_id},
                )
            await ConversationService.delete_conversation(private.id)
        previous = original
        for attempt in range(2):
            replacement = "user_" + uuid4().hex
            regenerated = await client.post(
                f"{path}/{previous}/regenerate",
                json={
                    "message_id": replacement,
                    "delivery": {"mode": "stream" if attempt else "complete", "verbose": True},
                },
            )
            assert regenerated.status_code == 200, regenerated.text
            if attempt:
                events = [json.loads(line[6:]) for line in regenerated.text.splitlines() if line.startswith("data: ")]
                assert events[-1]["type"] == "end", regenerated.text
            else:
                assert regenerated.json()["run_status"] == "completed", regenerated.text
            old = await ConversationService.get_conversation_part(previous)
            assert old.replaced_at is not None
            [run] = await _runs(harness.conversation_id, replacement)
            assert run.extra_metadata["accepted_request"]["request_fields_set"] == [
                "attachment_ids",
                "message",
                "model",
                "regenerate_after_user_part_id",
                "temperature",
            ]
            previous = replacement
        refused = await client.post(
            f"{path}/{original}/regenerate",
            json={
                "message_id": "superseded",
                "delivery": {"mode": "complete"},
            },
        )
        assert refused.status_code == 409, refused.text
    assert len(captured) == 4
    assert len(reads) == 3 and set(reads) == {(file_id, harness.tenant)}
    for agent_id, payload in captured:
        assert agent_id == selected
        assert payload["attachment_ids"] == [file_id]
        assert payload["model"] == MODEL and payload["temperature"] == 0.0
        assert "max_tokens" not in payload and "reasoning" not in payload
    active = await ConversationService.get_conversation_parts(harness.conversation_id)
    assert [(part.id, part.content) for part in active if part.part_type == "user"] == [(previous, "Read the evidence")]
    assert len([call for call in harness.provider.calls if call.agent == "ResearchAgent"]) == 3


@pytest.mark.parametrize("corruption", ["missing_fields", "missing_receipt", "text"])
async def test_regeneration_refuses_unreconstructable_input_before_replacement(chat, monkeypatch, corruption):  # noqa: F811
    client, agent, conversation = chat
    message, failed = await _failed_turn(client, agent, conversation, monkeypatch)
    metadata = failed.extra_metadata
    if corruption == "missing_receipt":
        metadata.pop("accepted_request")
    elif corruption == "missing_fields":
        metadata["accepted_request"].pop("request_fields_set")
    else:
        metadata["accepted_request"]["request"]["message"] = "Tampered receipt"
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text("UPDATE conversation_runs SET extra_metadata=CAST(:metadata AS jsonb) WHERE id=:id"),
            {"metadata": json.dumps(metadata), "id": failed.id},
        )
    response = await client.post(
        f"/api/v1/conversations/{conversation}/turns/{message}/regenerate",
        json={
            "message_id": "replacement",
            "delivery": {"mode": "complete"},
        },
    )
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "turn_regeneration_refused"
    assert (await ConversationService.get_conversation_part(message)).replaced_at is None
    assert len(await ConversationService.list_runs(conversation)) == 1


async def test_new_turn_rejects_creation_control_and_invalid_delivery_before_admission(chat):  # noqa: F811
    client, _agent, conversation = chat
    body = {"message_id": "new-turn", "content": {"message": "Hello"}, "delivery": {"mode": "complete"}}
    invalid = [
        {**body, "conversation_id": "another-conversation"},
        {**body, "regenerate_after_user_part_id": "earlier"},
        {**body, "retry_failed_turn": True},
        {**body, "response_variants": [{}, {}]},
        {**body, "content": {"message": "Hello", "title": "New shell"}},
        {**body, "delivery": {"mode": "stream", "url": "https://callback.test", "secret": "secret"}},
        {**body, "delivery": {"mode": "callback", "url": "https://callback.test"}},
        {**body, "delivery": {"mode": "complete", "verbose": "true"}},
        {**body, "agent_id": " padded "},
    ]
    for payload in invalid:
        response = await client.post(f"/api/v1/conversations/{conversation}/turns", json=payload)
        assert response.status_code == 422, response.text
    assert await ConversationService.list_runs(conversation) == []
    assert await ConversationService.get_conversation_parts(conversation) == []


async def test_regeneration_cannot_inherit_original_actor_authority_or_replace_unsettled_descendants(
    chat,  # noqa: F811
    monkeypatch,
):
    from agentflow_core.database.connection import get_current_tenant
    from agentflow_core.database.migration_models import ConversationPart

    client, agent, conversation = chat
    message, failed = await _failed_turn(client, agent, conversation, monkeypatch)
    editor = authenticated_principal_fixture(
        user_id=canonical_test_user_id("regenerate-editor"), tenant_name=get_current_tenant()
    )
    await ConversationService.upsert_grant(
        conversation_id=conversation, grantee_type="user", grantee_id=editor.user_id, access_level="editor"
    )
    path = f"/api/v1/conversations/{conversation}/turns/{message}/regenerate"
    body = {"message_id": "replacement", "delivery": {"mode": "complete"}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(editor)), base_url="http://test") as other:
        refused = await other.post(path, json=body)
    assert refused.status_code == 403, refused.text
    assert refused.json()["details"]["reason"] == "not_callers_turn"
    assert len(await ConversationService.list_runs(conversation)) == 1
    seq = await conversation_part_store.reserve_conversation_part_seq_block(conversation)
    async with get_async_session() as session, session.begin():
        session.add(
            ConversationPart(
                id="unsettled-descendant",
                conversation_id=conversation,
                seq=seq,
                part_type="tool_request",
                call_id="unsettled-tool",
                parent_call_id=failed.root_call_id,
                root_call_id=failed.root_call_id,
                status="running",
                tool_name="calculator",
                input_data={"number1": 6, "number2": 7, "operator": "*"},
            )
        )
    refused = await client.post(path, json=body)
    assert refused.status_code == 409, refused.text
    assert (await ConversationService.get_conversation_part(message)).replaced_at is None
    assert (await ConversationService.get_conversation_part("unsettled-descendant")).status == "running"
    assert len(await ConversationService.list_runs(conversation)) == 1
