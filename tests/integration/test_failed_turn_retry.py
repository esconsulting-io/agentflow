"""A failed chat turn is retried under its original identity, on real PostgreSQL.

The end-to-end case runs the production /chat path, root-turn lease and agent
turn loop against a scripted Anthropic endpoint. The refusal cases fail the
turn after admission (the last pre-hand-off step) so no model is needed.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
from typing import Any
import uuid

from fastapi import FastAPI
import httpx
import pytest
import sqlalchemy as sa

from agentflow_core import conversation_part_store
from agentflow_core.app import agent_chat_execution, agent_start_service as execution_endpoint
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.conversations.failed_turn_retry import FailedTurnRetryInFlight, admit_failed_turn_retry
from agentflow_core.app.endpoints import (
    chat_message_persistence,
    execution as execution_routes,
    shared as shared_endpoint,
)
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.database.prompt_store import PromptStore
from agentflow_core.database.user_settings_store import UserSettingsStore
from agentflow_core.execution import root_turn
from agentflow_core.execution.root_turn_leases import acquire_root_turn, release_root_turn
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.prompts.prompt_config_service import PromptConfigService
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.query_budget import measure_queries
from tests.integration.conftest import assign_calculator
from tests.integration.tools.background_children import (
    MODEL,
    BackgroundChildren,
    ProviderCall,
    ProviderError,
    ToolUse,
    block_text,
)

pytestmark = [pytest.mark.integration, pytest.mark.database]

OWNER = canonical_test_user_id("failed-turn-retry-owner")
QUESTION = "What is 6 times 7?"


def _app(principal: Any) -> FastAPI:
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(execution_routes.router, prefix="/api/v1")
    app.dependency_overrides[execution_routes.get_current_principal] = lambda: principal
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
    agent = await AgentCatalogStore(db).create_agent(
        AgentConfig(
            id=f"retry_agent_{uuid.uuid4().hex}",
            name=f"Retry{uuid.uuid4().hex}",
            is_system_agent=False,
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
        await ConversationStore(db).delete_conversation(conversation.id)
        await AgentCatalogStore(db).delete_agent(agent.id)


def _fail_after_admission(monkeypatch) -> None:
    async def fail(**_kwargs):
        raise RuntimeError("guardrail store unavailable")

    monkeypatch.setattr("agentflow_core.app.agent_chat_execution.prepare_prompt_guardrails", fail)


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
    response = await client.post(f"/api/v1/agents/{agent_id}/chat", json=_body(conversation_id, message_id))
    assert response.status_code == 500, response.text
    (failed,) = await _runs(conversation_id, message_id)
    assert failed.status == "failed"
    return message_id, failed


async def test_refusals_write_nothing(chat, monkeypatch):
    client, agent_id, conversation_id = chat
    message_id, failed = await _failed_turn(client, agent_id, conversation_id, monkeypatch)
    path = f"/api/v1/agents/{agent_id}/chat"
    snapshot = failed.extra_metadata["accepted_request"]
    assert snapshot["request"]["message"] == QUESTION
    assert "callback_secret" not in snapshot["request"] and "message_id" not in snapshot["request"]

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

    db = await get_database()
    other = await AgentCatalogStore(db).create_agent(
        AgentConfig(id=f"retry_other_{uuid.uuid4().hex}", name=f"RetryOther{uuid.uuid4().hex}", is_system_agent=False)
    )
    try:
        retargeted = await client.post(
            f"/api/v1/agents/{other.id}/chat", json=_body(conversation_id, message_id, retry_failed_turn=True)
        )
        assert retargeted.status_code == 422, retargeted.text
        assert retargeted.json()["detail"]["error_code"] == "accepted_input_changed"
        assert retargeted.json()["detail"]["fields"] == ["agent_id"]
    finally:
        await AgentCatalogStore(db).delete_agent(other.id)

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

    # An explicit once declaration remains uncertain too; only a captured no-effects declaration is replay-safe.
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text(
                "UPDATE conversation_parts SET extra_metadata=jsonb_build_object('tool_replay_policy','once') "
                "WHERE conversation_id=:conversation AND part_type='tool_request'"
            ),
            {"conversation": conversation_id},
        )
    once = await client.post(path, json=_body(conversation_id, message_id, retry_failed_turn=True))
    assert once.status_code == 409, once.text
    assert once.json()["detail"]["reason"] == "uncertain_tool_action"

    assert [run.id for run in await _runs(conversation_id, message_id)] == [failed.id]
    (user,) = [
        part for part in await ConversationService.get_conversation_parts(conversation_id) if part.part_type == "user"
    ]
    assert user.id == message_id and user.replaced_at is None


@pytest.mark.parametrize("newer_input", ["persisted_user", "accepted_user_missing", "admitted_turn"])
async def test_retry_refuses_a_newer_human_input_or_turn(chat, monkeypatch, newer_input):
    client, agent_id, conversation_id = chat
    message_id, failed = await _failed_turn(client, agent_id, conversation_id, monkeypatch)
    path = f"/api/v1/agents/{agent_id}/chat"
    newer_id = f"up_{uuid.uuid4().hex[:12]}"
    if newer_input == "admitted_turn":
        newer = await client.post(path, json=_body(conversation_id, newer_id, message="A newer question"))
        assert newer.status_code == 500, newer.text
    else:
        async with get_async_session() as session, session.begin():
            if newer_input == "accepted_user_missing":
                await session.execute(sa.text("DELETE FROM conversation_parts WHERE id=:id"), {"id": message_id})
            await session.execute(
                sa.text(
                    "INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content, status) "
                    "VALUES (:id, :conversation_id, 'user', 900000, 'A newer question', 'completed')"
                ),
                {"id": newer_id, "conversation_id": conversation_id},
            )
    response = await client.post(path, json=_body(conversation_id, message_id, retry_failed_turn=True))
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["reason"] == "turn_superseded"
    assert [run.id for run in await _runs(conversation_id, message_id)] == [failed.id]


async def test_retry_reuses_the_message_and_settles_its_own_run(chat, monkeypatch):
    client, agent_id, conversation_id = chat
    message_id, failed = await _failed_turn(client, agent_id, conversation_id, monkeypatch)
    original_user = await ConversationService.get_conversation_part(message_id, conversation_id=conversation_id)
    targets: list[dict[str, Any]] = []

    async def fail_again(**kwargs):
        targets.append(kwargs)
        raise RuntimeError("guardrail store unavailable")

    monkeypatch.setattr("agentflow_core.app.agent_chat_execution.prepare_prompt_guardrails", fail_again)
    path = f"/api/v1/agents/{agent_id}/chat"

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
    assert (user.id, user.seq, user.started_at, user.root_call_id) == (
        original_user.id,
        original_user.seq,
        original_user.started_at,
        original_user.root_call_id,
    )
    # The first attempt's error reply is retired; the retry's own is live.
    errors = [part for part in parts if (part.extra_metadata or {}).get("is_error")]
    assert {part.root_call_id for part in errors} == {second.root_call_id}

    # A retry of a failed retry repeats the same accepted input.
    again = await client.post(path, json=_body(conversation_id, message_id, retry_failed_turn=True, stream=True))
    assert again.status_code == 200, again.text
    async with asyncio.timeout(10):
        while len(runs := await _runs(conversation_id, message_id)) < 3 or runs[-1].status == "running":
            await asyncio.sleep(0.05)
    assert runs[-1].extra_metadata["retry_of_run_id"] == second.id


async def test_concurrent_retries_admit_one_run(chat, monkeypatch):
    client, agent_id, conversation_id = chat
    message_id, failed = await _failed_turn(client, agent_id, conversation_id, monkeypatch)
    accepted = failed.extra_metadata["accepted_request"]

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
            run_id=f"run_{uuid.uuid4().hex[:12]}",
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
    monkeypatch.setattr(root_turn, "ROOT_TURN_ACQUISITION_TIMEOUT_SECONDS", 0.5)
    holder = await acquire_root_turn(conversation_id, "background-follow-up")
    assert holder is not None
    try:
        busy = await client.post(
            f"/api/v1/agents/{agent_id}/chat", json=_body(conversation_id, message_id, retry_failed_turn=True)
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
    prepared_ranges = []
    prepare_run = agent_chat_execution.prepare_agent_chat_run

    async def capture_preparation(**kwargs):
        prepared = await prepare_run(**kwargs)
        prepared_ranges.append((prepared.initial_seq, prepared.seq_block_end, prepared.user_seq))
        return prepared

    monkeypatch.setattr("agentflow_core.app.agent_chat_execution.prepare_agent_chat_run", capture_preparation)

    def script(call: ProviderCall) -> list[str | ToolUse] | ProviderError:
        if call.agent != "MainAgent" or "calculator" not in call.tool_names:
            return ["Title"]
        if "calculator" not in call.last_tool_results() and not attempt["retry"]:
            return [ToolUse("calculator", {"number1": 6, "number2": 7, "operator": "*"})]
        if not attempt["retry"]:
            return ProviderError("provider connection interrupted")
        return ["6 times 7 is 42."]

    harness: BackgroundChildren = await children(script)
    from agentflow_core.agents.agent import Agent

    run_ranges = []
    run_agent = Agent.run

    def capture_run(agent, *args, **kwargs):
        if kwargs.get("conversation_id") == harness.conversation_id and kwargs.get("parent_call_id") is None:
            run_ranges.append((kwargs.get("initial_seq"), kwargs.get("seq_block_end")))
        return run_agent(agent, *args, **kwargs)

    monkeypatch.setattr(Agent, "run", capture_run)
    principal = authenticated_principal_fixture(user_id=harness.user_id, tenant_name=harness.tenant)
    agent_id = harness.agent_ids["MainAgent"]
    await assign_calculator(agent_id)
    message_id = f"up_{uuid.uuid4().hex[:12]}"
    body = _body(harness.conversation_id, message_id, model=MODEL)
    path = f"/api/v1/agents/{agent_id}/chat"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(principal)), base_url="http://t") as client:
        failed_response = await client.post(path, json=body)
        assert failed_response.status_code != 200 or failed_response.json()["run_status"] == "failed"
        (failed,) = await _runs(harness.conversation_id, message_id)
        assert failed.status == "failed", failed_response.text

        db = await get_database()
        async with get_async_session() as session:
            policy = (
                await session.execute(
                    sa.text(
                        "SELECT a.tool_id, a.config, a.assignment_source FROM agent_tools a "
                        "JOIN tools t ON t.id=a.tool_id WHERE a.agent_id=:id AND t.name='calculator'"
                    ),
                    {"id": agent_id},
                )
            ).one()
        calls_before = len(harness.provider.calls)
        attempt["retry"] = True
        try:
            assert await AgentCatalogStore(db).assign_tool_to_agent(
                agent_id, str(policy.tool_id), {"require_approval": True}
            )
            await shared_endpoint.invalidate_agent_resource_runtime_cache(
                agent_id, tools=True, operation="retry_policy_change"
            )
            retried = await client.post(
                f"/api/v1/conversations/{harness.conversation_id}/turns/{message_id}/retry",
                json={"stream": False, "verbose": True},
            )
            assert retried.status_code == 200, retried.text
            assert retried.json()["run_status"] == "completed", retried.text
            fresh, retry = prepared_ranges
            assert run_ranges == [(start, end) for start, end, _user in prepared_ranges]
            assert fresh[1] == fresh[0] - 1 + conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE
            assert retry[1] == retry[0] + conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE
            assert fresh[2] == retry[2] and retry[0] >= fresh[1]
        finally:
            async with get_async_session() as session, session.begin():
                await session.execute(
                    sa.text(
                        "UPDATE agent_tools SET config=CAST(:config AS jsonb), assignment_source=:source "
                        "WHERE agent_id=:agent AND tool_id=:tool"
                    ),
                    {
                        "config": json.dumps(policy.config),
                        "source": policy.assignment_source,
                        "agent": agent_id,
                        "tool": policy.tool_id,
                    },
                )
            await shared_endpoint.invalidate_agent_resource_runtime_cache(
                agent_id, tools=True, operation="retry_policy_restored"
            )
        persisted_before_replay = await ConversationService.get_conversation_parts(harness.conversation_id)
        runs_before_replay = await _runs(harness.conversation_id, message_id)
        provider_count = len(harness.provider.calls)
        completed = await client.post(
            f"/api/v1/conversations/{harness.conversation_id}/turns/{message_id}/retry", json={"stream": False}
        )
        assert completed.status_code == 409, completed.text
        assert completed.json()["detail"]["reason"] == "turn_not_failed"
        completed_stream = await client.post(path, json={**body, "retry_failed_turn": True, "stream": True})
        assert completed_stream.status_code == 409, completed_stream.text
        assert completed_stream.json()["detail"]["reason"] == "turn_not_failed"
        replay = await client.post(path, json=body)
        assert replay.status_code == 200, replay.text
        assert replay.json()["already_processed"] is True
        assert replay.json()["assistant_part_id"] == retried.json()["assistant_part_id"]
        stream_replay = await client.post(path, json={**body, "stream": True})
        assert stream_replay.status_code == 200, stream_replay.text
        stream_events = [json.loads(line[6:]) for line in stream_replay.text.splitlines() if line.startswith("data: ")]
        recovery = next(event["content"] for event in stream_events if event["type"] == "stream_recovery")
        assert recovery["already_processed"] is True and recovery["run_status"] == "completed"
        assert recovery["assistant_part_id"] == retried.json()["assistant_part_id"]
        assert len(harness.provider.calls) == provider_count
        assert [run.id for run in await _runs(harness.conversation_id, message_id)] == [
            run.id for run in runs_before_replay
        ]
        persisted_after_replay = await ConversationService.get_conversation_parts(harness.conversation_id)
        assert [(part.id, part.seq, part.status) for part in persisted_after_replay] == [
            (part.id, part.seq, part.status) for part in persisted_before_replay
        ]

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


async def test_retry_recovers_a_completed_read_whose_result_was_not_durable(children, agent_registry, monkeypatch):
    from agentflow_core.agents import tool_executor
    from agentflow_core.execution_contract import HANDLER_COMPLETE_EXECUTION_PART

    phase = {"retry": False, "calls": 0}

    def script(call: ProviderCall) -> list[str | ToolUse] | ProviderError:
        if call.agent != "MainAgent" or "calculator" not in call.tool_names:
            return ["Title"]
        if phase["retry"]:
            phase["calls"] += 1
            return (
                [ToolUse("calculator", {"number1": 6, "number2": 7, "operator": "*"})]
                if phase["calls"] == 1
                else ["6 times 7 is 42."]
            )
        return [ToolUse("calculator", {"number1": 6, "number2": 7, "operator": "*"})]

    harness = await children(script)
    principal = authenticated_principal_fixture(user_id=harness.user_id, tenant_name=harness.tenant)
    agent_id = harness.agent_ids["MainAgent"]
    await assign_calculator(agent_id)
    original_enqueue = tool_executor.enqueue_outbox
    interrupted_results = []

    async def unavailable_completion(handler, payload, **kwargs):
        if handler == HANDLER_COMPLETE_EXECUTION_PART:
            interrupted_results.append(payload["output_data"])
            raise OSError("Result journal unavailable before commit")
        return await original_enqueue(handler, payload, **kwargs)

    monkeypatch.setattr(tool_executor, "enqueue_outbox", unavailable_completion)
    message_id = f"up_{uuid.uuid4().hex[:12]}"
    body = _body(harness.conversation_id, message_id, model=MODEL)
    path = f"/api/v1/agents/{agent_id}/chat"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(principal)), base_url="http://t") as client:
        await client.post(path, json=body)
        [failed] = await _runs(harness.conversation_id, message_id)
        assert failed.status == "failed"
        assert [result["result"] for result in interrupted_results] == ["Result: 42"]
        parts = await ConversationService.get_conversation_parts(harness.conversation_id)
        [request] = [part for part in parts if part.part_type == "tool_request"]
        assert request.extra_metadata["tool_replay_policy"] == "none"
        assert not [part for part in parts if part.part_type == "tool_response"]
        monkeypatch.setattr(tool_executor, "enqueue_outbox", original_enqueue)
        phase["retry"] = True
        retried = await client.post(path, json={**body, "retry_failed_turn": True})
        assert retried.status_code == 200, retried.text
        assert retried.json()["run_status"] == "completed", retried.text
        runs = await _runs(harness.conversation_id, message_id)
        assert [(run.id, run.status) for run in runs] == [(failed.id, "failed"), (runs[1].id, "completed")]
        parts = await ConversationService.get_conversation_parts(harness.conversation_id)
        assert len([part for part in parts if part.part_type == "user"]) == 1
        [result] = [part for part in parts if part.part_type == "tool_response" and part.status == "completed"]
        assert result.output_data["result"] == "Result: 42"
        assert not [part for part in parts if part.part_type == "tool_request" and part.status in {"queued", "running"}]
        assert phase["calls"] == 2
        async with get_async_session() as session:
            retained = (
                await session.execute(
                    sa.text("SELECT replaced_at,input_data,root_call_id FROM conversation_parts WHERE id=:id"),
                    {"id": request.id},
                )
            ).one()
        assert retained.replaced_at is not None
        assert retained.input_data == request.input_data and retained.root_call_id == failed.root_call_id


async def test_retry_does_not_replay_the_failed_attempts_artifact_validation_result(children, agent_registry):
    """Fails when a retried turn is shown the validation result for a response the retry discarded."""
    attempt = {"retry": False}
    rejected = '<html_canvas>{"title": "T", "html": "<script>alert(1)</script>"}</html_canvas>'

    def script(call: ProviderCall) -> list[str | ToolUse] | ProviderError:
        if call.agent != "MainAgent" or "load_artifact_spec" not in call.tool_names:
            return ["Title"]
        if attempt["retry"]:
            return ["6 times 7 is 42."]
        if "<artifact_validation>" not in call.all_text():
            return [rejected]
        return ProviderError("provider connection interrupted")

    harness: BackgroundChildren = await children(script)
    principal = authenticated_principal_fixture(user_id=harness.user_id, tenant_name=harness.tenant)
    message_id = f"up_{uuid.uuid4().hex[:12]}"
    body = _body(harness.conversation_id, message_id, model=MODEL)
    path = f"/api/v1/agents/{harness.agent_ids['MainAgent']}/chat"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(principal)), base_url="http://t") as client:
        failed_response = await client.post(path, json=body)
        (failed,) = await _runs(harness.conversation_id, message_id)
        assert failed.status == "failed", failed_response.text
        failed_calls = [call for call in harness.provider.calls if call.agent == "MainAgent"]
        # Validation feedback is escaped server text. The original markup is independently quoted for repair.
        from xml.etree import ElementTree

        feedback = (
            failed_calls[-1].all_text().split("<artifact_validation>", 1)[1].split("</artifact_validation>", 1)[0]
        )
        feedback_text = ElementTree.fromstring(f"<feedback>{feedback}</feedback>").text
        assert feedback_text is not None
        assert "html: Unsupported HTML tag <script>" in feedback_text
        assert rejected not in feedback_text
        assert rejected in failed_calls[-1].all_text().split("</artifact_validation>", 1)[1]

        calls_before = len(harness.provider.calls)
        attempt["retry"] = True
        retried = await client.post(path, json={**body, "retry_failed_turn": True})
        assert retried.status_code == 200, retried.text
        assert retried.json()["run_status"] == "completed", retried.text

    (retry_call,) = [call for call in harness.provider.calls[calls_before:] if call.agent == "MainAgent"]
    assert "<artifact_validation>" not in retry_call.all_text()
    assert "html_canvas" not in "".join(_user_texts(retry_call))
    assert sum(QUESTION in text for text in _user_texts(retry_call)) == 1


@pytest.mark.parametrize("failure_stage", ["run_write", "run_commit", "input_write", "input_commit"])
async def test_retry_recovers_accepted_input_persistence_failures(children, agent_registry, monkeypatch, failure_stage):
    def script(call: ProviderCall) -> list[str | ToolUse]:
        if call.agent != "MainAgent" or "calculator" not in call.tool_names:
            return ["Title"]
        if "calculator" not in call.last_tool_results():
            return [ToolUse("calculator", {"number1": 6, "number2": 7, "operator": "*"})]
        return ["6 times 7 is 42."]

    harness: BackgroundChildren = await children(script)
    principal = authenticated_principal_fixture(user_id=harness.user_id, tenant_name=harness.tenant)
    conversation_id = harness.conversation_id
    agent_id = harness.agent_ids["MainAgent"]
    await assign_calculator(agent_id)
    message_id = f"up_{uuid.uuid4().hex[:12]}"
    path = f"/api/v1/agents/{agent_id}/chat"
    body = _body(conversation_id, message_id, model=MODEL)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(principal)), base_url="http://t") as client:
        with monkeypatch.context() as injection:
            if failure_stage == "run_write":

                async def fail_acceptance_write(**_kwargs):
                    raise RuntimeError("accepted run could not be persisted")

                injection.setattr(ConversationService, "create_run", fail_acceptance_write)
            elif failure_stage == "run_commit":
                real_accept = execution_endpoint.accept_chat_turn

                async def lose_commit_ack(**kwargs):
                    await real_accept(**kwargs)
                    raise RuntimeError("acceptance committed but acknowledgement was lost")

                injection.setattr(execution_endpoint, "accept_chat_turn", lose_commit_ack)
            else:
                real_persist = chat_message_persistence._persist_user_message

                async def fail_input(**kwargs):
                    if failure_stage == "input_commit":
                        await real_persist(**kwargs)
                    raise RuntimeError("user input persistence failed")

                injection.setattr(chat_message_persistence, "_persist_user_message", fail_input)
            initial = await client.post(path, json=body)
        assert initial.status_code == 500, initial.text
        if failure_stage == "run_write":
            assert await _runs(conversation_id, message_id) == []
            assert await ConversationService.get_conversation_part(message_id, conversation_id=conversation_id) is None
            assert harness.provider.calls == []
            # Nothing was accepted. The same ordinary submit can now be accepted without fabricating a retry receipt.
            resubmitted = await client.post(path, json=body)
            assert resubmitted.status_code == 200, resubmitted.text
            assert resubmitted.json()["run_status"] == "completed"
            (accepted,) = await _runs(conversation_id, message_id)
            assert accepted.status == "completed"
            parts = await ConversationService.get_conversation_parts(conversation_id)
            assert [part.id for part in parts if part.part_type == "user"] == [message_id]
            assert [part.tool_name for part in parts if part.part_type == "tool_request"] == ["calculator"]
            return
        (failed,) = await _runs(conversation_id, message_id)
        assert failed.status == "failed"
        receipt = failed.extra_metadata["accepted_request"]
        original_parts = await ConversationService.get_conversation_parts(conversation_id)
        assert not [
            part for part in original_parts if part.part_type in {"tool_request", "sub_agent_request", "agent_text"}
        ]
        original_user = next((part for part in original_parts if part.id == message_id), None)
        assert (original_user is not None) == (failure_stage == "input_commit")
        assert not [
            call for call in harness.provider.calls if call.agent == "MainAgent" and "calculator" in call.tool_names
        ]

        retried = await client.post(path, json={**body, "retry_failed_turn": True})
    assert retried.status_code == 200, retried.text
    assert retried.json()["run_status"] == "completed"
    first, second = await _runs(conversation_id, message_id)
    assert (first.id, first.status, second.status) == (failed.id, "failed", "completed")
    assert second.extra_metadata["accepted_request"] == receipt
    assert second.extra_metadata["retry_of_run_id"] == failed.id
    user = await ConversationService.get_conversation_part(message_id, conversation_id=conversation_id)
    assert user is not None and user.content == QUESTION
    assert user.started_at == datetime.fromisoformat(receipt["user_started_at"])
    if original_user is not None:
        assert user.seq == original_user.seq
    parts = await ConversationService.get_conversation_parts(conversation_id)
    assert [part.id for part in parts if part.part_type == "user"] == [message_id]
    tool_requests = [part for part in parts if part.part_type == "tool_request"]
    assert [part.tool_name for part in tool_requests] == ["calculator"]
    tool_responses = [part for part in parts if part.part_type == "tool_response"]
    assert [(part.call_id, part.status) for part in tool_responses] == [(tool_requests[0].call_id, "completed")]
    answer = [part for part in parts if part.part_type == "agent_text" and part.root_call_id == second.root_call_id]
    assert answer[-1].content == "6 times 7 is 42."
    provider_calls = [
        call for call in harness.provider.calls if call.agent == "MainAgent" and "calculator" in call.tool_names
    ]
    assert len(provider_calls) == 2
    for call in provider_calls:
        assert sum(QUESTION in text for text in _user_texts(call)) == 1


@pytest.mark.parametrize("changed_owner", ["agent", "prompt", "settings"])
async def test_retry_admits_current_execution_configuration_changes(chat, monkeypatch, changed_owner):
    client, agent_id, conversation_id = chat
    db = await get_database()
    block = None
    previous_settings = await UserSettingsStore(db).get_user_settings(OWNER)
    if changed_owner == "prompt":
        agent = await shared_endpoint.get_agent_by_id(agent_id)
        block = await PromptStore(db).create_prompt_block(
            name=f"retry_policy_{uuid.uuid4().hex[:8]}",
            description="Retry accepted prompt",
            message="system",
            block_type="static",
            mode="cached",
            scope="conversation",
            tags=[],
            order=None,
            ttl=None,
            agents=[],
            owner_agent_id=agent_id,
            body="Use the original approved policy.",
            available=True,
            created_by_user_id=OWNER,
        )
        prompt_configs = PromptConfigService()
        config = await prompt_configs.get_tenant_prompt_config(agent_id=agent_id)
        assert config is not None
        catalog = {
            row.name: row
            for row in await PromptStore(db).list_prompt_blocks(agent_name=agent.name, owner_agent_id=agent_id)
        }
        insert_at = next(
            (
                i
                for i, name in enumerate(config.block_ids)
                if (catalog[name].type, catalog[name].message) != ("static", "system")
            ),
            len(config.block_ids),
        )
        await prompt_configs.publish_tenant_prompt_config(
            agent_id=agent_id,
            agent_name=agent.name,
            role=agent.role,
            block_ids=[*config.block_ids[:insert_at], block.name, *config.block_ids[insert_at:]],
            actor_user_id=OWNER,
            expected_revision=config.revision,
            block_mutations=[],
        )
    try:
        message_id, failed = await _failed_turn(client, agent_id, conversation_id, monkeypatch)
        # Released a15 receipts have no added root-ID field; the immutable Run already owns it.
        original_receipt = failed.extra_metadata["accepted_request"]
        assert "agent_id" not in original_receipt
        assert failed.extra_metadata["agent_id"] == agent_id
        if changed_owner == "agent":
            await AgentCatalogStore(db).update_agent(agent_id, {"max_turns": 7})
            await shared_endpoint.invalidate_agent_resource_runtime_cache(
                agent_id, tools=False, operation="retry_agent_configuration_changed"
            )
        elif changed_owner == "prompt":
            async with get_async_session() as session, session.begin():
                await session.execute(
                    sa.text("UPDATE prompt_blocks SET body=:body, revision=revision+1 WHERE id=:id"),
                    {"body": "Use the newly approved policy.", "id": block.id},
                )
        else:
            from agentflow_core.settings.run_preferences import load_user_settings

            settings = await load_user_settings(OWNER)
            settings["personalization"]["aboutUser"] = "A changed execution persona"
            await UserSettingsStore(db).replace_user_settings(OWNER, settings)
        with measure_queries(db.engine.sync_engine) as queries:
            changed = await client.post(
                f"/api/v1/agents/{agent_id}/chat", json=_body(conversation_id, message_id, retry_failed_turn=True)
            )
        # The original receipt remains authoritative. Refingerprinting every prompt
        # body across delegated agents on retry cannot affect admission or the new receipt.
        assert not [
            sql
            for sql in queries.statements
            if "prompt_blocks.body" in sql and "UNION ALL" in sql and "prompt_configs" in sql
        ]
        # The intentional guardrail-store failure is downstream of actual retry admission.
        # This proves admission under current configuration, not a successful provider response.
        assert changed.status_code == 500, changed.text
        first, retried = await _runs(conversation_id, message_id)
        assert first.id == failed.id and retried.id != failed.id
        assert retried.status == "failed" and retried.extra_metadata["retry_of_run_id"] == failed.id
        assert retried.extra_metadata["accepted_request"] == original_receipt
    finally:
        if block is not None:
            async with get_async_session() as session, session.begin():
                await session.execute(sa.text("DELETE FROM prompt_blocks WHERE id=:id"), {"id": block.id})
        if changed_owner == "settings":
            if previous_settings is not None:
                await UserSettingsStore(db).replace_user_settings(OWNER, previous_settings.settings)
            else:
                async with get_async_session() as session, session.begin():
                    await session.execute(sa.text("DELETE FROM user_settings WHERE user_id=:id"), {"id": OWNER})


async def test_retry_refuses_legacy_request_only_receipt(chat, monkeypatch):
    client, agent_id, conversation_id = chat
    message_id, failed = await _failed_turn(client, agent_id, conversation_id, monkeypatch)
    metadata = {**failed.extra_metadata, "accepted_request": failed.extra_metadata["accepted_request"]["request"]}
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.text("UPDATE conversation_runs SET extra_metadata=CAST(:metadata AS jsonb) WHERE id=:id"),
            {"id": failed.id, "metadata": json.dumps(metadata)},
        )
    refused = await client.post(
        f"/api/v1/agents/{agent_id}/chat", json=_body(conversation_id, message_id, retry_failed_turn=True)
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["reason"] == "accepted_input_unavailable"
    assert [run.id for run in await _runs(conversation_id, message_id)] == [failed.id]
