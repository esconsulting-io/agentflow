"""Canonical delivery-only retry restores accepted input and retains admission fencing."""

import asyncio
import json

import pytest
import sqlalchemy as sa

from agentflow_core.app import agent_chat_execution
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session
from tests.integration.test_failed_turn_retry import (  # noqa: F401
    _body,
    _failed_turn,
    _runs,
    agent_registry,
    chat,
)

pytestmark = [pytest.mark.integration, pytest.mark.database]


def _path(conversation, message):
    return f"/api/v1/conversations/{conversation}/turns/{message}/retry"


async def test_canonical_retry_preserves_unset_input_and_rejects_execution_overrides(chat, monkeypatch):  # noqa: F811
    client, agent_id, conversation = chat
    message, failed = await _failed_turn(client, agent_id, conversation, monkeypatch)
    assert failed.extra_metadata["accepted_request"]["request_fields_set"] == ["message"]
    user = await ConversationService.get_conversation_part(message, conversation_id=conversation)
    captured = []
    start = agent_chat_execution.start_agent_chat

    async def capture(**kwargs):
        captured.append((kwargs["id"], set(kwargs["request"].model_fields_set)))
        return await start(**kwargs)

    monkeypatch.setattr("agentflow_core.app.agent_chat_execution.start_agent_chat", capture)
    refused = await client.post(_path(conversation, message), json={"stream": False, "message": "Changed"})
    assert refused.status_code == 422
    assert captured == []
    retried = await client.post(_path(conversation, message), json={"stream": False, "verbose": True})
    assert retried.status_code == 500, retried.text  # The same controlled post-admission guardrail-store failure.
    assert captured == [
        (agent_id, {"message", "conversation_id", "message_id", "stream", "verbose", "retry_failed_turn"})
    ]
    runs = await _runs(conversation, message)
    assert len(runs) == 2
    assert runs[-1].extra_metadata["accepted_request"] == failed.extra_metadata["accepted_request"]
    assert runs[-1].extra_metadata["retry_of_run_id"] == failed.id
    retained = await ConversationService.get_conversation_part(message, conversation_id=conversation)
    assert (retained.id, retained.seq, retained.started_at) == (user.id, user.seq, user.started_at)


@pytest.mark.parametrize("corruption", ["missing_fields", "invalid_fields", "missing_receipt"])
async def test_canonical_retry_refuses_unreconstructable_receipts_without_writes(chat, monkeypatch, corruption):  # noqa: F811
    client, agent, conversation = chat
    message, failed = await _failed_turn(client, agent, conversation, monkeypatch)
    metadata = failed.extra_metadata
    if corruption == "missing_receipt":
        metadata.pop("accepted_request")
    elif corruption == "missing_fields":
        metadata["accepted_request"].pop("request_fields_set")
    else:
        metadata["accepted_request"]["request_fields_set"] = ["message", "not_a_request_field"]
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text("UPDATE conversation_runs SET extra_metadata=CAST(:metadata AS jsonb) WHERE id=:id"),
            {"metadata": json.dumps(metadata), "id": failed.id},
        )
    response = await client.post(_path(conversation, message), json={"stream": False})
    assert response.status_code == 409, response.text
    expected = "accepted_field_set_unavailable" if corruption == "missing_fields" else "accepted_input_unavailable"
    assert response.json()["detail"]["reason"] == expected
    assert [run.id for run in await _runs(conversation, message)] == [failed.id]
    if corruption == "missing_fields":
        legacy = await client.post(
            f"/api/v1/agents/{agent}/chat", json=_body(conversation, message, retry_failed_turn=True)
        )
        assert legacy.status_code == 500, legacy.text  # The retained explicit client request still admits normally.
        runs = await _runs(conversation, message)
        assert len(runs) == 2 and runs[-1].extra_metadata["retry_of_run_id"] == failed.id


async def test_concurrent_canonical_retries_admit_one_successor(chat, monkeypatch):  # noqa: F811
    client, agent, conversation = chat
    message, failed = await _failed_turn(client, agent, conversation, monkeypatch)
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause(**_kwargs):
        entered.set()
        await release.wait()
        raise RuntimeError("controlled guardrail store failure")

    monkeypatch.setattr("agentflow_core.app.agent_chat_execution.prepare_prompt_guardrails", pause)
    first = asyncio.create_task(client.post(_path(conversation, message), json={"stream": False}))
    try:
        async with asyncio.timeout(5):
            await entered.wait()
        second = await client.post(_path(conversation, message), json={"stream": False})
        assert second.status_code == 409, second.text
        assert second.headers["X-AgentFlow-Error-Code"] == "turn_in_flight"
    finally:
        release.set()
        response = await first
    assert response.status_code == 500
    runs = await _runs(conversation, message)
    assert len(runs) == 2
    assert runs[-1].extra_metadata["retry_of_run_id"] == failed.id


async def test_canonical_retry_requires_original_actor_even_for_conversation_editor(chat, monkeypatch):  # noqa: F811
    import httpx

    from agentflow_core.database.connection import get_current_tenant
    from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
    from tests.integration.test_failed_turn_retry import _app

    client, agent, conversation = chat
    message, failed = await _failed_turn(client, agent, conversation, monkeypatch)
    editor = authenticated_principal_fixture(
        user_id=canonical_test_user_id("retry-editor"), tenant_name=get_current_tenant()
    )
    await ConversationService.upsert_grant(
        conversation_id=conversation, grantee_type="user", grantee_id=editor.user_id, access_level="editor"
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(editor)), base_url="http://test") as other:
        response = await other.post(_path(conversation, message), json={"stream": False})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["reason"] == "not_callers_turn"
    assert [run.id for run in await _runs(conversation, message)] == [failed.id]


async def test_canonical_retry_preserves_machine_chat_scope_and_owned_turn(chat, monkeypatch):  # noqa: F811
    import httpx

    from agentflow_core.app.endpoints.principal_guards import MACHINE_AGENT_CHAT_SCOPE
    from agentflow_core.database.connection import get_current_tenant
    from tests.fixtures.principals import authenticated_principal_fixture
    from tests.integration.test_failed_turn_retry import _app

    _, agent, _ = chat
    tenant = get_current_tenant()
    machine = authenticated_principal_fixture(
        user_id="svc|canonical-retry",
        principal_type="machine",
        tenant_name=tenant,
        token_scopes=[MACHINE_AGENT_CHAT_SCOPE],
    )
    conversation = await ConversationService.create_conversation(
        owner_user_id=machine.user_id, agent_id=agent, title="Machine retry"
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app(machine)), base_url="http://test"
        ) as client:
            message, failed = await _failed_turn(client, agent, conversation.id, monkeypatch)
        unscoped = machine.model_copy(update={"token_scopes": ()})
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app(unscoped)), base_url="http://test"
        ) as client:
            refused = await client.post(_path(conversation.id, message), json={"stream": False})
        assert refused.status_code == 403, refused.text
        assert [run.id for run in await _runs(conversation.id, message)] == [failed.id]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app(machine)), base_url="http://test"
        ) as client:
            admitted = await client.post(_path(conversation.id, message), json={"stream": False})
        assert admitted.status_code == 500, admitted.text  # Reaches the controlled failure after real retry admission.
        runs = await _runs(conversation.id, message)
        assert len(runs) == 2 and runs[-1].extra_metadata["retry_of_run_id"] == failed.id
    finally:
        await ConversationService.delete_conversation(conversation.id)


async def test_canonical_retry_cannot_reopen_a_superseded_failed_turn(chat, monkeypatch):  # noqa: F811
    client, agent, conversation = chat
    message, failed = await _failed_turn(client, agent, conversation, monkeypatch)
    later_message, later = await _failed_turn(client, agent, conversation, monkeypatch)
    response = await client.post(_path(conversation, message), json={"stream": False})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["reason"] == "turn_superseded"
    assert [run.id for run in await _runs(conversation, message)] == [failed.id]
    assert [run.id for run in await _runs(conversation, later_message)] == [later.id]
