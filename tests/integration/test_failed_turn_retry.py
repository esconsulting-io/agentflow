"""A failed chat turn is retried under its original identity (ES-443), on real PostgreSQL.

The end-to-end case runs the production /chat path, root-turn lease and agent
turn loop against a scripted Anthropic endpoint. The refusal cases fail the
turn after admission (the last pre-hand-off step) so no model is needed.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any
import uuid

from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa

from app.endpoints import execution as execution_endpoint, shared as shared_endpoint
from app.endpoints.failed_turn_retry import accepted_chat_request
from app.endpoints.shared import BaseAgentRequest
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.database.connection import get_async_session, get_database
from framework.models.agent_models import AgentConfig
from framework.services.conversation_root_turn_service import acquire_root_turn, release_root_turn
from framework.services.conversation_service import ConversationService
from framework.services.failed_turn_retry import FailedTurnRetryInFlight, admit_failed_turn_retry
from framework.utils import conversation_serializer
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.tools.background_children import (
    MODEL,
    BackgroundChildren,
    ProviderCall,
    ProviderError,
    ToolUse,
    background_children,
    block_text,
)

pytestmark = [pytest.mark.integration, pytest.mark.database]

OWNER = canonical_test_user_id("failed-turn-retry-owner")
QUESTION = "What is 6 times 7?"


def _app(principal: Any) -> FastAPI:
    app = FastAPI()
    app.include_router(execution_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[execution_endpoint.get_current_principal] = lambda: principal
    return app


@pytest.fixture
def agent_registry():
    try:
        previous = shared_endpoint.get_agent_registry()
    except RuntimeError:
        previous = None
    shared_endpoint.set_agent_registry(DatabaseBackedRegistry())
    yield
    shared_endpoint.set_agent_registry(previous)


@pytest.fixture
async def chat(bootstrapped_tenant, agent_registry):
    principal = authenticated_principal_fixture(user_id=OWNER, tenant_name=bootstrapped_tenant)
    db = await get_database()
    agent = await db.create_agent(
        AgentConfig(
            id=f"retry_agent_{uuid.uuid4().hex}",
            name=f"Retry{uuid.uuid4().hex}",
            is_system_agent=False,
            enable_reflection=False,
            llm_config={"model": "openai/gpt-5.4"},
        )
    )
    conversation = await ConversationService.create_conversation(
        owner_user_id=OWNER, title="Existing conversation", agent_id=agent.id
    )
    try:
        transport = httpx.ASGITransport(app=_app(principal))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield client, agent.id, conversation.id
    finally:
        await db.delete_conversation(conversation.id)
        await db.delete_agent(agent.id)


def _fail_after_admission(monkeypatch) -> None:
    async def fail(**_kwargs):
        raise RuntimeError("guardrail store unavailable")

    monkeypatch.setattr(execution_endpoint, "prepare_prompt_guardrails", fail)


def _body(conversation_id: str, message_id: str, **overrides: Any) -> dict[str, Any]:
    return {
        "message": QUESTION,
        "conversation_id": conversation_id,
        "message_id": message_id,
        "stream": False,
        **overrides,
    }


async def _runs(conversation_id: str, message_id: str) -> list[sa.Row]:
    async with get_async_session() as session:
        return list(
            (
                await session.execute(
                    sa.text(
                        "SELECT id, status, root_call_id, extra_metadata FROM conversation_runs "
                        "WHERE conversation_id=:conversation_id AND message_id=:message_id ORDER BY started_at, id"
                    ),
                    {"conversation_id": conversation_id, "message_id": message_id},
                )
            ).all()
        )


async def _failed_turn(client, agent_id: str, conversation_id: str, monkeypatch) -> tuple[str, sa.Row]:
    _fail_after_admission(monkeypatch)
    message_id = f"up_{uuid.uuid4().hex[:12]}"
    response = await client.post(f"/api/v1/agent/{agent_id}/chat", json=_body(conversation_id, message_id))
    assert response.status_code == 500, response.text
    (failed,) = await _runs(conversation_id, message_id)
    assert failed.status == "failed"
    return message_id, failed


async def test_refusals_write_nothing(chat, monkeypatch):
    client, agent_id, conversation_id = chat
    message_id, failed = await _failed_turn(client, agent_id, conversation_id, monkeypatch)
    path = f"/api/v1/agent/{agent_id}/chat"
    snapshot = failed.extra_metadata["accepted_request"]
    assert snapshot["message"] == QUESTION
    assert "callback_secret" not in snapshot and "message_id" not in snapshot

    changed = await client.post(
        path, json=_body(conversation_id, message_id, message="What is 6 plus 7?", retry_failed_turn=True)
    )
    assert changed.status_code == 422, changed.text
    assert changed.headers["X-AgentFlow-Error-Code"] == "accepted_input_changed"
    assert changed.json()["detail"]["fields"] == ["message"]
    assert changed.json()["detail"]["run_id"] == failed.id

    unknown = await client.post(
        path, json=_body(conversation_id, f"up_{uuid.uuid4().hex[:12]}", retry_failed_turn=True)
    )
    assert unknown.status_code == 409 and unknown.json()["detail"]["reason"] == "accepted_turn_missing"

    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text(
                "INSERT INTO conversation_parts (id, conversation_id, part_type, seq, call_id, parent_call_id, "
                "root_call_id, tool_name, input_data, status) VALUES (:id, :conversation_id, 'tool_request', "
                "900000, :call_id, :root, :root, 'send_mail', '{}', 'running')"
            ),
            {
                "id": f"req_{uuid.uuid4().hex[:12]}",
                "conversation_id": conversation_id,
                "call_id": f"call_{uuid.uuid4().hex[:12]}",
                "root": failed.root_call_id,
            },
        )
    uncertain = await client.post(path, json=_body(conversation_id, message_id, retry_failed_turn=True))
    assert uncertain.status_code == 409, uncertain.text
    detail = uncertain.json()["detail"]
    assert detail["error_code"] == "turn_recovery_required"
    assert detail["reason"] == "uncertain_tool_action" and detail["retryable"] is False

    assert [run.id for run in await _runs(conversation_id, message_id)] == [failed.id]
    (user,) = [
        part for part in await ConversationService.get_conversation_parts(conversation_id) if part.part_type == "user"
    ]
    assert user.id == message_id and user.replaced_at is None


async def test_retry_reuses_the_message_and_settles_its_own_run(chat, monkeypatch):
    client, agent_id, conversation_id = chat
    message_id, failed = await _failed_turn(client, agent_id, conversation_id, monkeypatch)
    original_user = await ConversationService.get_conversation_part(message_id, conversation_id=conversation_id)
    targets: list[dict[str, Any]] = []

    async def fail_again(**kwargs):
        targets.append(kwargs)
        raise RuntimeError("guardrail store unavailable")

    monkeypatch.setattr(execution_endpoint, "prepare_prompt_guardrails", fail_again)
    path = f"/api/v1/agent/{agent_id}/chat"

    retried = await client.post(path, json=_body(conversation_id, message_id, retry_failed_turn=True))

    assert retried.status_code == 500, retried.text
    first, second = await _runs(conversation_id, message_id)
    assert (first.id, first.status) == (failed.id, "failed")
    assert second.status == "failed" and second.root_call_id != failed.root_call_id
    assert second.extra_metadata["retry_of_run_id"] == failed.id
    assert second.extra_metadata["accepted_request"] == failed.extra_metadata["accepted_request"]
    (target,) = targets
    assert target["message_id"] == message_id and target["target_user_seq"] == original_user.seq
    assert target["target_assistant_seq"] > original_user.seq
    parts = await ConversationService.get_conversation_parts(conversation_id)
    assert [part.id for part in parts if part.part_type == "user"] == [message_id]
    user = next(part for part in parts if part.id == message_id)
    assert (user.seq, user.started_at) == (original_user.seq, original_user.started_at)
    # The first attempt's error reply is retired; the retry's own is live.
    errors = [part for part in parts if (part.extra_metadata or {}).get("is_error")]
    assert {part.root_call_id for part in errors} == {second.root_call_id}

    # A retry of a retry repeats the same request; a completed turn is not retried.
    again = await client.post(path, json=_body(conversation_id, message_id, retry_failed_turn=True, stream=True))
    assert again.status_code == 200, again.text
    async with asyncio.timeout(10):
        while len(runs := await _runs(conversation_id, message_id)) < 3 or runs[-1].status == "running":
            await asyncio.sleep(0.05)
    assert runs[-1].extra_metadata["retry_of_run_id"] == second.id
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text("UPDATE conversation_runs SET status='completed' WHERE id=:id"), {"id": runs[-1].id}
        )
    completed = await client.post(path, json=_body(conversation_id, message_id, retry_failed_turn=True))
    assert completed.status_code == 409 and completed.json()["detail"]["reason"] == "turn_not_failed"


async def test_concurrent_retries_admit_one_run(chat, monkeypatch):
    client, agent_id, conversation_id = chat
    message_id, failed = await _failed_turn(client, agent_id, conversation_id, monkeypatch)
    accepted = accepted_chat_request(BaseAgentRequest(**_body(conversation_id, message_id)))

    async def admit() -> str:
        admission = await admit_failed_turn_retry(
            conversation_id=conversation_id,
            message_id=message_id,
            root_call_id=f"agent_{uuid.uuid4().hex[:12]}",
            user_id=OWNER,
            agent_id=agent_id,
            stream=False,
            origin_type="user_chat",
            client_call_id=None,
            accepted_request=accepted,
        )
        return admission.run_id

    results = await asyncio.gather(admit(), admit(), return_exceptions=True)

    admitted = [result for result in results if isinstance(result, str)]
    refused = [result for result in results if isinstance(result, FailedTurnRetryInFlight)]
    assert len(admitted) == 1 and len(refused) == 1, results
    assert refused[0].run_id == admitted[0]
    assert sorted(run.status for run in await _runs(conversation_id, message_id)) == ["failed", "running"]


async def test_busy_root_turn_returns_retryable_503(chat, monkeypatch):
    client, agent_id, conversation_id = chat
    message_id, failed = await _failed_turn(client, agent_id, conversation_id, monkeypatch)
    monkeypatch.setattr(conversation_serializer, "ROOT_TURN_ACQUISITION_TIMEOUT_SECONDS", 0.5)
    holder = await acquire_root_turn(conversation_id, "background-follow-up")
    assert holder is not None
    try:
        busy = await client.post(
            f"/api/v1/agent/{agent_id}/chat", json=_body(conversation_id, message_id, retry_failed_turn=True)
        )
    finally:
        await release_root_turn(holder.authority)

    assert busy.status_code == 503, busy.text
    assert busy.headers["X-AgentFlow-Error-Code"] == "root_turn_busy"
    first, second = await _runs(conversation_id, message_id)
    assert first.id == failed.id and second.status == "failed"


# ---------------------------------------------------------------------------
# End to end: the model sees the original question once, then the completed
# tool exchange of the failed attempt, and does not repeat the tool.
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def children(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[..., Any]]:
    async with background_children(monkeypatch) as start:
        yield start


def _user_texts(call: ProviderCall) -> list[str]:
    texts = []
    for message in call.messages:
        if message["role"] != "user":
            continue
        content = message["content"]
        blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
        texts.extend(block_text([block]) for block in blocks if block.get("type") == "text")
    return texts


async def test_retry_answers_the_original_question_after_its_completed_tool(children, agent_registry, monkeypatch):
    attempt = {"retry": False}

    def script(call: ProviderCall) -> list[str | ToolUse] | ProviderError:
        if call.agent != "MainAgent" or "calculator" not in call.tool_names:
            return ["Title"]
        if "calculator" not in call.last_tool_results() and not attempt["retry"]:
            return [ToolUse("calculator", {"number1": 6, "number2": 7, "operator": "*"})]
        if not attempt["retry"]:
            return ProviderError("provider connection interrupted")
        return ["6 times 7 is 42."]

    harness: BackgroundChildren = await children(script)
    principal = authenticated_principal_fixture(user_id=harness.user_id, tenant_name=harness.tenant)
    agent_id = harness.agent_ids["MainAgent"]
    message_id = f"up_{uuid.uuid4().hex[:12]}"
    body = _body(harness.conversation_id, message_id, model=MODEL)
    path = f"/api/v1/agent/{agent_id}/chat"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(principal)), base_url="http://t") as client:
        failed_response = await client.post(path, json=body)
        assert failed_response.status_code != 200 or failed_response.json()["run_status"] == "failed"
        (failed,) = await _runs(harness.conversation_id, message_id)
        assert failed.status == "failed", failed_response.text

        attempt["retry"] = True
        calls_before = len(harness.provider.calls)
        retried = await client.post(path, json={**body, "retry_failed_turn": True})

    assert retried.status_code == 200, retried.text
    assert retried.json()["run_status"] == "completed", retried.text
    first, second = await _runs(harness.conversation_id, message_id)
    assert (first.id, first.status) == (failed.id, "failed") and second.status == "completed"
    (retry_call,) = [
        call
        for call in harness.provider.calls[calls_before:]
        if call.agent == "MainAgent" and "calculator" in call.tool_names
    ]
    assert [text for text in _user_texts(retry_call) if QUESTION in text] != []
    assert sum(QUESTION in text for text in _user_texts(retry_call)) == 1
    question_index = next(
        index
        for index, message in enumerate(retry_call.messages)
        if message["role"] == "user" and QUESTION in block_text(message["content"])
    )
    result_index = next(
        index
        for index, message in enumerate(retry_call.messages)
        if isinstance(message["content"], list)
        and any(block.get("type") == "tool_result" for block in message["content"])
    )
    assert question_index < result_index
    assert "42" in block_text(retry_call.messages[result_index]["content"])
    assert "Agent run failed" not in retry_call.all_text()
    parts = await ConversationService.get_conversation_parts(harness.conversation_id)
    assert [part.id for part in parts if part.part_type == "user"] == [message_id]
    assert len([part for part in parts if part.part_type == "tool_request"]) == 1
    answer = [part for part in parts if part.part_type == "agent_text" and part.root_call_id == second.root_call_id]
    assert [part.content for part in answer][-1] == "6 times 7 is 42."
