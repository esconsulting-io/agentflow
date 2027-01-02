"""Non-blocking ``ask_question`` against real PostgreSQL.

The root agent runs its real turn loop (scripted LLM, real tool dispatch, real
persistence). The user answers through the real ``POST /questions/{id}/respond``
route. The answer reaches the agent either mid-turn through the root delivery
rail or, after the turn ended, through exactly one hidden follow-up turn driven
by the real outbox handler and batch-job processor.
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest
from sqlalchemy import text

from agentflow_core import conversation_part_store
from agentflow_core.agents import nonblocking_questions
from agentflow_core.agents.agent import Agent
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.question_answer_follow_up import (
    question_answer_follow_up_job_id,
    question_answer_follow_up_seed_part_id,
    trigger_question_answer_follow_up,
)
from agentflow_core.app.conversations.timeline_service import TimelineBuilder
from agentflow_core.app.endpoints import questions as questions_endpoint
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.bundled.tools.internal import ask_question as ask_question_module
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.context.tool_context import build_internal_proxy_principal, clear_context, service_principal_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session, get_database, tenant_context
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.llm.tenant_resolution import ResolvedTenantModel
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.models.executable import EventType
from agentflow_core.models.system_events import ROOT_MID_TURN_DELIVERY_TRIGGER_TYPES
from agentflow_core.outbox_service import drain_outbox
from agentflow_core.tools.runtime_context import build_tool_runtime_context, tool_runtime_scope
from agentflow_core.utils.datetime_utils import utc_now_naive
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]

_QUESTION = {
    "id": "format",
    "prompt": "Which export format do you want?",
    "options": [{"id": "csv", "label": "CSV"}, {"id": "pdf", "label": "PDF"}],
}
_ASSUMPTION_REPLY = "I'll assume CSV for now and continue."
_RECONCILED_REPLY = "Switching the export to PDF."


async def _sql(statement: str, **params: Any) -> list[Any]:
    async with get_async_session() as session:
        result = await session.execute(text(statement), params)
        rows = list(result.mappings().all()) if result.returns_rows else []
        await session.commit()
        return rows


@pytest.fixture
async def question_chat(processing_tenant: str, monkeypatch: pytest.MonkeyPatch):
    """An owned agent row, conversation, and asking user bound to the request context."""

    async def _resolve_model(_tenant_id, model, **_kwargs):
        return ResolvedTenantModel(
            model=model,
            policy=TenantModelPolicy(
                mode="platform", configured_providers=frozenset({"openai"}), allowed_models=frozenset()
            ),
        )

    monkeypatch.setattr("agentflow_core.agents.agent_run.resolve_tenant_model", _resolve_model)
    # The answer transaction schedules an inline outbox apply; tests drain the
    # committed row explicitly instead of racing that background task.
    monkeypatch.setattr(nonblocking_questions, "schedule_outbox_apply", lambda *_args: None)

    suffix = uuid4().hex[:12]
    user_id = canonical_test_user_id(f"nbq-{suffix}")
    agent_id = f"agent_nbq_{suffix}"
    db = await get_database()
    now = utc_now_naive()
    await AgentCatalogStore(db).create_agent(
        AgentConfig(
            id=agent_id,
            name=agent_id,
            description="Non-blocking question contract agent",
            icon="test",
            sub_agent_count=0,
            llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.0},
            created_at=now,
            updated_at=now,
            is_active=True,
        )
    )
    conversation = await ConversationService.create_conversation(
        owner_user_id=user_id, agent_id=agent_id, title="Non-blocking question"
    )
    conversation_id = conversation.id
    clear_context()
    try:
        # Bind both tenant vars, as the auth dependency does for a request.
        async with tenant_context(processing_tenant):
            set_full_context_fixture(bearer_token=None, tenant_id=processing_tenant, user_id=user_id)
            yield SimpleNamespace(tenant=processing_tenant, user_id=user_id, agent_id=agent_id, id=conversation_id)
    finally:
        clear_context()
        async with tenant_context(processing_tenant):
            await _sql("DELETE FROM conversations WHERE id = :id", id=conversation_id)
            await AgentCatalogStore(db).delete_agent(agent_id)


def _respond_client(user_id: str) -> httpx.AsyncClient:
    tenant = os.environ["TENANT"]
    app = FastAPI()
    app.include_router(questions_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=user_id, tenant_name=tenant
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _respond(user_id: str, request_id: str, answers: dict[str, Any]) -> httpx.Response:
    async with _respond_client(user_id) as client:
        return await client.post(f"/api/v1/questions/{request_id}/respond", json={"answers": answers})


def _ask_call(question: dict[str, Any] = _QUESTION) -> SimpleNamespace:
    arguments: dict[str, Any] = {"questions": [question]}
    return SimpleNamespace(
        id=f"call_{uuid4().hex[:10]}",
        function=SimpleNamespace(name="ask_question", arguments=json.dumps(arguments)),
    )


def _agent(llm: MockLLMService) -> Agent:
    agent = Agent(
        name="MainAgent",
        llm_service=llm,
        llm_config={"model": "openai/gpt-5.4-mini"},
        max_turns=4,
    )
    agent.register_tool(ask_question_module.ask_question.get())
    return agent


async def _run_root_turn(
    question_chat: SimpleNamespace, agent: Agent, *, prompt: str, eval_environment: str | None = None
) -> list[Any]:
    """Run one root turn exactly as a chat request does: persisted user part, then ``Agent.run``."""
    seq = await conversation_part_store.reserve_conversation_part_seq_block(question_chat.id, block_size=2)
    message_id = f"msg_{uuid4().hex[:10]}"
    root_call_id = f"agent_{uuid4().hex[:10]}"
    await ConversationService.add_user_message_part(
        conversation_id=question_chat.id,
        content=prompt,
        seq=seq,
        part_id=message_id,
        root_call_id=root_call_id,
    )
    return [
        event
        async for event in agent.run(
            input=prompt,
            stream=False,
            verbose=False,
            call_id=root_call_id,
            conversation_id=question_chat.id,
            message_id=message_id,
            conversation_history=[],
            initial_seq=seq + 1,
            history_preloaded=True,
            user_id=question_chat.user_id,
            request_context=RuntimeContext(
                memory_enabled=True,
                agent_invocation_mode=AgentInvocationMode.DIRECT,
                interactive_client=True,
                eval_environment=eval_environment,
                context_snapshots={agent.name: {}},
            ),
        )
    ]


async def _question_rows(conversation_id: str) -> list[Any]:
    return await _sql(
        "SELECT id, status, answers, delivered_root_call_id FROM nonblocking_questions WHERE conversation_id = :id",
        id=conversation_id,
    )


def _messages_text(llm_call: dict[str, Any]) -> str:
    return json.dumps(llm_call["messages"], default=str)


async def _process_follow_up_job(question_chat: SimpleNamespace, request_id: str) -> None:
    """Drain the committed outbox row and run the batch job it created, as the workers do."""
    from agentflow_core.workers.agent_jobs import process_artifact_goal_follow_up_job
    from agentflow_core.workers.batch_worker import _request_payload_from_job

    async with tenant_context(question_chat.tenant):
        await drain_outbox()
    job_id = question_answer_follow_up_job_id(request_id)
    rows = await _sql("SELECT created_by_user_id, metadata FROM batch_jobs WHERE id = :job_id", job_id=job_id)
    assert len(rows) == 1, f"expected exactly one follow-up job {job_id}"
    metadata = rows[0]["metadata"]
    payload = _request_payload_from_job({}, metadata)
    payload["operation"] = metadata["operation"]
    async with tenant_context(question_chat.tenant):
        await process_artifact_goal_follow_up_job(
            job_id,
            request_payload=payload,
            tenant_id=question_chat.tenant,
            user_id=rows[0]["created_by_user_id"],
        )
    (job,) = await _sql("SELECT status, error FROM batch_jobs WHERE id = :job_id", job_id=job_id)
    assert (job["status"], job["error"]) == ("completed", None)


async def test_nonblocking_ask_returns_pending_and_the_turn_completes(question_chat):
    llm = MockLLMService(
        responses=[None, _ASSUMPTION_REPLY],
        tool_calls_responses=[[_ask_call()], []],
    )
    events = await _run_root_turn(question_chat, _agent(llm), prompt="Export my report")

    required = [event for event in events if event.type is EventType.QUESTION_REQUIRED]
    assert len(required) == 1
    assert required[0].content["wait_for_answer"] is False
    assert required[0].content["questions"][0]["allow_freeform"] is True
    assert required[0].metadata.description == "Question asked — continuing"
    assert not [event for event in events if event.type in {EventType.QUESTION_ANSWERED, EventType.ERROR}]
    request_id = required[0].content["id"]

    # The tool result the model saw on its next call is the exact pending contract.
    tool_messages = [m for m in llm.calls_made[1]["messages"] if m.get("role") == "tool"]
    assert len(tool_messages) == 1
    assert json.loads(tool_messages[0]["content"]) == {
        "status": "pending",
        "message": "The answer will arrive in this conversation.",
    }
    assert len(llm.calls_made) == 2
    assert [row["status"] for row in await _question_rows(question_chat.id)] == ["pending"]
    runs_waiting = await _sql(
        "SELECT count(*) AS n FROM conversation_markers WHERE conversation_id = :id AND source_id = :rid",
        id=question_chat.id,
        rid=request_id,
    )
    assert runs_waiting[0]["n"] == 0

    # After reload the timeline still offers the card as answerable.
    parts = await ConversationService.get_conversation_parts(question_chat.id, limit=None)
    timeline_questions = _timeline_question_events(parts)
    assert [(e["content"]["id"], e["content"]["status"], e["content"]["answers"]) for e in timeline_questions] == [
        (request_id, "pending", None)
    ]


def _timeline_question_events(parts: list[Any]) -> list[dict[str, Any]]:
    messages = TimelineBuilder(parts, []).build()
    return [
        event
        for message in messages
        if message.get("role") == "assistant"
        for event in message["unifiedEvents"]
        if event.get("type") == "question_required"
    ]


@pytest.mark.parametrize("answer", ["pdf", "Excel workbook", None], ids=["option", "free-text", "skip"])
async def test_response_after_turn_triggers_exactly_one_follow_up_turn(
    question_chat, monkeypatch: pytest.MonkeyPatch, answer
):
    # A different worker must reconstruct the original task and the answer from storage alone.
    first = MockLLMService(responses=[None, _ASSUMPTION_REPLY], tool_calls_responses=[[_ask_call()], []])
    events = await _run_root_turn(question_chat, _agent(first), prompt="Export my report", eval_environment="generic")
    request_id = next(e for e in events if e.type is EventType.QUESTION_REQUIRED).content["id"]
    llm = MockLLMService(responses=["Acknowledged."])

    async def _create_from_db(_agent_id: str, **_kwargs: Any) -> Agent:
        return _agent(llm)

    monkeypatch.setattr(AgentFactory, "create_from_db", _create_from_db)

    answers = {} if answer is None else {"format": answer}
    status = "skipped" if answer is None else "answered"
    response = await _respond(question_chat.user_id, request_id, answers)
    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "question_id": request_id,
        "responder": question_chat.user_id,
        "status": status,
    }

    await _process_follow_up_job(question_chat, request_id)

    assert len(llm.calls_made) == 1
    follow_up_messages = _messages_text(llm.calls_made[0])
    assert "Export my report" in follow_up_messages
    assert _ASSUMPTION_REPLY in follow_up_messages
    assert follow_up_messages.count("<question_answered") == 1
    if answer is None:
        assert "The user skipped these questions:" in follow_up_messages
        assert _QUESTION["prompt"] in follow_up_messages
        assert "The user answered:" not in follow_up_messages
        assert (await _respond(question_chat.user_id, request_id, {"format": "pdf"})).status_code == 404
    else:
        assert f"Answer: {'PDF' if answer == 'pdf' else answer}" in follow_up_messages
    seed_id = question_answer_follow_up_seed_part_id(request_id)
    assert await ConversationService.get_conversation_part(seed_id) is not None

    # A retried or duplicated job must not wake the agent a second time.
    await trigger_question_answer_follow_up(conversation_id=question_chat.id, request_id=request_id)
    assert len(llm.calls_made) == 1

    parts = await ConversationService.get_conversation_parts(question_chat.id, limit=None)
    assert [(e["content"]["status"], e["content"]["answers"]) for e in _timeline_question_events(parts)] == [
        (status, answers)
    ]
    answered_events = [
        p for p in parts if p.part_type == "system_event" and p.extra_metadata["trigger_type"] == "question_answered"
    ]
    assert len(answered_events) == 1
    assert answered_events[0].extra_metadata["question_request_id"] == request_id


@pytest.mark.parametrize("skip", [False, True], ids=["answer", "skip"])
async def test_response_during_active_run_is_delivered_mid_turn_without_follow_up(question_chat, skip):
    class _AnswersWhileFinalTurnStreams(MockLLMService):
        async def create_chat_completion(self, *args: Any, **kwargs: Any) -> Any:
            if self.call_count == 1:
                # The user answers while the agent is producing what it thinks is its final reply.
                (row,) = await _question_rows(question_chat.id)
                response = await _respond(question_chat.user_id, row["id"], {} if skip else {"format": "pdf"})
                assert response.status_code == 200
            return await super().create_chat_completion(*args, **kwargs)

    llm = _AnswersWhileFinalTurnStreams(
        responses=[None, _ASSUMPTION_REPLY, _RECONCILED_REPLY],
        tool_calls_responses=[[_ask_call()], [], []],
    )
    events = await _run_root_turn(question_chat, _agent(llm), prompt="Export my report")
    root_call_id = events[0].root_call_id
    request_id = next(e for e in events if e.type is EventType.QUESTION_REQUIRED).content["id"]

    # The completion-boundary recheck saw the answer and granted one more turn,
    # whose model call carried it as a delivered continuation.
    assert len(llm.calls_made) == 3
    assert "<question_answered" not in _messages_text(llm.calls_made[1])
    assert ("The user skipped these questions:" if skip else "Answer: PDF") in _messages_text(llm.calls_made[2])
    (row,) = await _question_rows(question_chat.id)
    assert (row["status"], row["delivered_root_call_id"]) == ("answered", root_call_id)

    await _process_follow_up_job(question_chat, request_id)
    assert len(llm.calls_made) == 3
    assert await ConversationService.get_conversation_part(question_answer_follow_up_seed_part_id(request_id)) is None


async def test_second_answer_and_wrong_user_are_rejected(question_chat):
    request_id = await _ask_directly(question_chat)
    intruder = canonical_test_user_id(f"nbq-intruder-{uuid4().hex[:8]}")

    forbidden = await _respond(intruder, request_id, {"format": "csv"})
    assert forbidden.status_code == 403
    assert [row["status"] for row in await _question_rows(question_chat.id)] == ["pending"]

    invalid = await _respond(question_chat.user_id, request_id, {"format": "   "})
    assert invalid.status_code == 400
    assert [row["status"] for row in await _question_rows(question_chat.id)] == ["pending"]

    assert (await _respond(question_chat.user_id, request_id, {"format": "csv"})).status_code == 200
    again = await _respond(question_chat.user_id, request_id, {"format": "pdf"})
    assert again.status_code == 404
    assert again.json() == {"detail": "Question request not found, expired, or already processed"}
    (row,) = await _question_rows(question_chat.id)
    assert (row["status"], row["answers"]) == ("answered", {"format": "csv"})
    answered = await _sql(
        "SELECT count(*) AS n FROM conversation_parts WHERE conversation_id = :id "
        "AND extra_metadata->>'trigger_type' = 'question_answered'",
        id=question_chat.id,
    )
    assert answered[0]["n"] == 1
    outbox = await _sql(
        "SELECT count(*) AS n FROM persistence_outbox WHERE handler = 'question_answer_follow_up' "
        "AND payload->>'request_id' = :rid",
        rid=request_id,
    )
    assert outbox[0]["n"] == 1


async def test_invalid_payload_for_an_answered_question_is_already_processed(question_chat):
    request_id = await _ask_directly(question_chat)
    assert (await _respond(question_chat.user_id, request_id, {"format": "csv"})).status_code == 200

    late = await _respond(question_chat.user_id, request_id, {"format": "   "})
    assert late.status_code == 404
    assert late.json() == {"detail": "Question request not found, expired, or already processed"}
    (row,) = await _question_rows(question_chat.id)
    assert (row["status"], row["answers"]) == ("answered", {"format": "csv"})


async def _ask_directly(question_chat: SimpleNamespace) -> str:
    runtime = build_tool_runtime_context(
        call_id=f"call_{uuid4().hex[:8]}",
        parent_call_id="root_call",
        root_call_id="root_call",
        conversation_id=question_chat.id,
        user_id=question_chat.user_id,
        request_context=RuntimeContext(memory_enabled=True, interactive_client=True),
    )
    with tool_runtime_scope(runtime):
        items = [item async for item in ask_question_module.ask_question([_QUESTION], runtime=runtime)]
    return items[0].content["id"]


async def test_pending_choice_saved_before_typed_answers_can_be_answered_after_reload(question_chat):
    llm = MockLLMService(responses=[None, _ASSUMPTION_REPLY], tool_calls_responses=[[_ask_call()], []])
    await _run_root_turn(question_chat, _agent(llm), prompt="Export my report")
    # The answer service and the timeline read separate copies of the original question.
    (row,) = await _sql(
        "UPDATE nonblocking_questions SET questions = jsonb_set(questions, '{0,allow_freeform}', 'false') "
        "WHERE conversation_id = :id RETURNING id",
        id=question_chat.id,
    )
    await _sql(
        "UPDATE conversation_parts SET extra_metadata = "
        "jsonb_set(extra_metadata, '{interaction_payload,questions,0,allow_freeform}', 'false') "
        "WHERE conversation_id = :id AND extra_metadata->'interaction_payload'->>'id' = :request_id",
        id=question_chat.id,
        request_id=row["id"],
    )
    parts = await ConversationService.get_conversation_parts(question_chat.id, limit=None)
    (event,) = _timeline_question_events(parts)
    assert event["content"]["questions"][0]["allow_freeform"] is True

    answers = {"format": "Excel workbook"}
    assert (await _respond(question_chat.user_id, row["id"], answers)).status_code == 200
    (saved,) = await _question_rows(question_chat.id)
    assert saved["answers"] == answers


async def _scheduled_ask(question_chat, questions):
    runtime = build_tool_runtime_context(
        call_id="scheduled-ask",
        root_call_id="scheduled-turn",
        conversation_id=question_chat.id,
        request_context=RuntimeContext(memory_enabled=True, automated=True),
    )
    return [
        event
        async for event in ask_question_module.ask_question.get().run(input={"questions": questions}, runtime=runtime)
    ]


async def test_scheduled_question_requires_a_human_even_with_a_persisted_conversation(question_chat):
    with service_principal_context(question_chat.tenant):
        events = await _scheduled_ask(question_chat, [_QUESTION])
    (error,) = [event for event in events if event.type is EventType.ERROR]
    assert error.content["error_type"] == "VALIDATION_ERROR"
    assert not any(event.type is EventType.QUESTION_REQUIRED for event in events)
    assert await _question_rows(question_chat.id) == []


async def test_question_is_durable_without_a_live_client(question_chat):
    principal = build_internal_proxy_principal(tenant_id=question_chat.tenant, user_id=question_chat.user_id)
    set_full_context_fixture(None, question_chat.tenant, question_chat.user_id, auth_principal=principal)
    questions = [
        {**_QUESTION, "allow_multiple": True},
        {"id": "title", "prompt": "What title?", "allow_multiple": True},
    ]
    events = await _scheduled_ask(question_chat, questions)
    (card,) = [event.content for event in events if event.type is EventType.QUESTION_REQUIRED]
    request_id = card["id"]
    (row,) = await _question_rows(question_chat.id)
    assert (row["id"], row["status"]) == (request_id, "pending")
    answers = {"format": ["pdf", "Workbook"], "title": "Monthly report"}
    assert (await _respond(question_chat.user_id, request_id, answers)).status_code == 200
    (saved,) = await _question_rows(question_chat.id)
    assert saved["answers"] == answers


async def test_rail_query_returns_only_root_deliverable_events_past_the_turn(question_chat):
    """The one per-turn query: deliverable kinds, root scope, past the run's user message, nothing else."""

    async def _event(part_id: str, seq: int, trigger_type: str, parent_call_id: str | None = None) -> None:
        await _sql(
            "INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content, parent_call_id, "
            "extra_metadata) VALUES (:id, :cid, 'system_event', :seq, 'x', :parent, CAST(:meta AS jsonb))",
            id=part_id,
            cid=question_chat.id,
            seq=seq,
            parent=parent_call_id,
            meta=json.dumps({"trigger_type": trigger_type}),
        )

    await _event("before_turn", 1, "question_answered")
    await _event("artifact", 3, "artifact_action")
    await _event("answer", 4, "question_answered")
    await _event("summary", 5, "artifact_summary")
    await _event("nested", 6, "question_answered", parent_call_id="sub_call")

    parts = await ConversationService.get_root_deliverable_system_event_parts_after_seq(
        conversation_id=question_chat.id,
        after_seq=2,
        trigger_types=ROOT_MID_TURN_DELIVERY_TRIGGER_TYPES,
    )
    assert [part.id for part in parts] == ["artifact", "answer"]
