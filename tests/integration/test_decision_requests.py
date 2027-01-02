"""Exercise both inbox transports' shared service and the REST wire against real tenant storage."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
import httpx
import pytest
import sqlalchemy as sa

from agentflow_core.agents import nonblocking_questions
from agentflow_core.agents.nonblocking_questions import create_nonblocking_question
from agentflow_core.app.api_errors import ApiError, api_error_handler, request_validation_error_handler
from agentflow_core.app.endpoints import decision_requests
from agentflow_core.app.middleware.auth import dependencies
from agentflow_core.config.settings import settings
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.migration_models import (
    Agent,
    Conversation,
    ConversationGrant,
    ConversationPart,
    ConversationRun,
    DecisionRequest,
    NonblockingQuestion,
    PersistenceOutbox,
)
from agentflow_core.decision_requests import service
from agentflow_core.decision_requests.errors import (
    DecisionConflict,
    DecisionForbidden,
    DecisionInvalid,
    DecisionLimitExceeded,
    DecisionNotFound,
)
from agentflow_core.decision_requests.models import CreateDecision, InboxContext
from agentflow_core.models.question_models import QuestionItem, QuestionRequest
from agentflow_core.utils.principal_ref import PrincipalRef
from agentflow_core.workers.scheduled_job_handlers import handle_decision_request_reaper
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]

_ROOT = "/api/v1/decision-requests"


@pytest.fixture
def inbox(processing_tenant: str, monkeypatch: pytest.MonkeyPatch) -> InboxContext:
    monkeypatch.setattr(settings, "DECISION_INBOX_ENABLED", True)
    return InboxContext(
        tenant=processing_tenant,
        principal=authenticated_principal_fixture(user_id=str(uuid4()), tenant_name=processing_tenant),
        connection_id=str(uuid4()),
        client_id="calendar",
    )


def _request() -> CreateDecision:
    return CreateDecision.model_validate(
        {
            "title": "Which day?",
            "options": [{"id": "mon", "label": "Monday"}, {"id": "tue", "label": "Tuesday"}],
            "source": "Schedule",
            "idempotency_key": uuid4().hex,
            "recommended_option_id": "mon",
        }
    )


@pytest.fixture
async def question(inbox: InboxContext) -> QuestionRequest:
    agent_id = str(uuid4())
    async with get_async_session() as session, session.begin():
        session.add(Agent(id=agent_id, name="Planner"))
    chat = await ConversationService.create_conversation(
        owner_user_id=inbox.principal.user_id, agent_id=agent_id, title="Calendar"
    )
    question = QuestionRequest(
        tool_name="ask_question",
        conversation_id=chat.id,
        user_id=inbox.principal.user_id,
        call_id=str(uuid4()),
        questions=[QuestionItem(id="day", prompt="Which date?", allow_freeform=True)],
    )
    await create_nonblocking_question(question, root_call_id=str(uuid4()))
    return question


async def test_delegated_actor_creates_reads_and_skips_while_bare_machine_cannot(
    inbox: InboxContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RequestValidationError, request_validation_error_handler)
    app.include_router(decision_requests.router, prefix="/api/v1")
    machine = {
        "sub": str(uuid4()),
        "iss": "https://login.example.org",
        "tenant": inbox.tenant,
        "token_use": "client_credentials",
        "client_id": "scheduler",
        "scope": "agentflow:agent:chat",
    }
    person = {"sub": str(uuid4()), "iss": machine["iss"], "tenant": inbox.tenant, "token_use": "user_exchange"}
    actor = {
        **machine,
        "token_use": "user_exchange",
        "actor_user_id": person["sub"],
        "actor_issuer": person["iss"],
        "actor_provider": "agentflow-auth",
    }
    user_id = PrincipalRef(provider="agentflow-auth", issuer=person["iss"], subject=person["sub"], kind="human").user_id
    current = machine

    async def verify(*_args, **_kwargs):
        return "auth_service", current

    monkeypatch.setattr(dependencies, "verify_token_for_request", verify)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": f"Bearer {uuid4().hex}"},
    ) as client:
        payload = _request().model_dump(mode="json")
        refused = await client.post(_ROOT, json=payload)
        assert (refused.status_code, refused.json()["code"]) == (403, "permission_denied")
        current = {**actor, "scope": ""}
        refused = await client.get(_ROOT)
        assert (refused.status_code, refused.json()["code"]) == (403, "delegated_scope_required")
        current = actor
        created = await client.post(_ROOT, json=payload)
        assert created.status_code == 201
        item = created.json()
        assert item["kind"] == "request"
        assert item["questions"] == [_request().question().model_dump()]
        path = f"{_ROOT}/{item['id']}"
        async with get_async_session() as session:
            row = await session.get(DecisionRequest, item["id"])
            assert row is not None
            assert (row.user_id, row.client_id, row.responder, row.answered_via) == (user_id, "scheduler", None, None)
        again = await client.post(_ROOT, json=payload)
        assert again.status_code == 200 and again.json() == item
        conflict = await client.post(_ROOT, json={**payload, "title": "Different?"})
        assert (conflict.status_code, conflict.json()["code"]) == (409, "decision_request_conflict")
        current = person
        assert (await client.get(_ROOT)).json() == {"decisions": [item], "next_cursor": None}
        invalid = await client.post(f"{path}/answer", json={"answers": {"wrong": "private answer"}})
        assert (invalid.status_code, invalid.json()["code"]) == (400, "decision_request_invalid")
        assert "private answer" not in invalid.text
        skipped = await client.post(f"{path}/answer", json={})
        assert skipped.status_code == 200 and skipped.json()["status"] == "skipped"
        assert (await client.get(path)).json() == skipped.json()
        async with get_async_session() as session:
            row = await session.get(DecisionRequest, item["id"])
            assert row is not None
            assert (row.user_id, row.responder, row.answered_via) == (user_id, user_id, "rest")
        conflict = await client.post(f"{path}/withdraw")
        assert (conflict.status_code, conflict.json()["code"]) == (409, "decision_request_conflict")
        current = {**person, "sub": str(uuid4())}
        assert (await client.get(_ROOT, params={"status": "all"})).json() == {"decisions": [], "next_cursor": None}
        for method, suffix, data in (("GET", "", None), ("POST", "/answer", {}), ("POST", "/withdraw", None)):
            missing = await client.request(method, path + suffix, json=data)
            assert (missing.status_code, missing.json()["code"]) == (404, "decision_request_not_found")
        monkeypatch.setattr(settings, "DECISION_INBOX_ENABLED", False)
        disabled = await client.post(_ROOT, json=payload)
        assert (disabled.status_code, disabled.json()["code"]) == (404, "decision_inbox_disabled")


async def test_racing_creates_and_answers_have_one_winner(inbox: InboxContext) -> None:
    payload = _request()
    results = await asyncio.gather(*(service.create_decision(inbox, payload) for _ in range(2)))
    decision = results[0][0]
    assert results[1][0] == decision
    assert sorted(created for _, created in results) == [False, True]
    answers = await asyncio.gather(
        service.answer_decision(inbox, decision.id, {"choice": "mon"}),
        service.answer_decision(inbox, decision.id, {"choice": "Next week"}),
        return_exceptions=True,
    )
    winner = await service.get_decision(inbox, decision.id)
    assert winner.status == "answered"
    assert winner.answers in ({"choice": "mon"}, {"choice": "Next week"})
    assert answers.count(winner) == 1
    assert sum(isinstance(value, DecisionConflict) for value in answers) == 1
    assert await service.create_decision(inbox, payload) == (winner, False)
    async with get_async_session() as session:
        row = await session.get(DecisionRequest, winner.id)
        assert row is not None
        assert (row.user_id, row.responder, row.answered_via) == (
            inbox.principal.user_id,
            inbox.principal.user_id,
            "mcp",
        )


async def test_mixed_page_has_stable_ties_constant_queries_and_no_shift_after_removal(
    inbox: InboxContext, question: QuestionRequest
) -> None:
    requests = [(await service.create_decision(inbox, _request()))[0] for _ in range(12)]
    moment = datetime.now(UTC)
    async with get_async_session() as session, session.begin():
        await session.execute(sa.update(DecisionRequest).values(created_at=moment))
        await session.execute(sa.update(NonblockingQuestion).values(created_at=moment))
    ids = sorted([question.id, *(item.id for item in requests)])
    engine = (await get_database()).engine.sync_engine
    statements: list[str] = []

    def capture(_connection: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(statement)

    sa.event.listen(engine, "before_cursor_execute", capture)
    try:
        first = await service.list_decisions(inbox, limit=1)
        assert len(statements) == 1
        statements.clear()
        all_items = await service.list_decisions(inbox, status="all")
        assert len(statements) == 1
    finally:
        sa.event.remove(engine, "before_cursor_execute", capture)
    assert [item.id for item in all_items.decisions] == ids[::-1]
    assert [item.id for item in first.decisions] == ids[:1]
    await service.answer_decision(inbox, first.decisions[0].id, {})
    with pytest.raises(DecisionInvalid):
        await service.list_decisions(inbox, cursor=first.next_cursor, status="all")
    remaining = await service.list_decisions(inbox, cursor=first.next_cursor)
    assert [item.id for item in remaining.decisions] == ids[1:]
    assert remaining.next_cursor is None
    assert [item.id for item in (await service.list_decisions(inbox, status="closed")).decisions] == ids[:1]


@pytest.mark.parametrize("competitor", ["inbox", "chat"])
async def test_chat_answer_stays_in_chat_and_opens_exactly_one_follow_up(
    inbox: InboxContext, question: QuestionRequest, competitor: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = await service.get_decision(inbox, question.id)
    assert (item.kind, item.title, item.source, item.conversation_title) == (
        "agent_question",
        "Which date?",
        "Planner",
        "Calendar",
    )
    with pytest.raises(DecisionInvalid):
        await service.withdraw_decision(inbox, question.id)
    # Keep the committed outbox entry for inspection, without a competing background consumer.
    monkeypatch.setattr(nonblocking_questions, "schedule_outbox_apply", lambda *_: None)

    async def answer(day: str, via: str) -> bool:
        if via == "chat":
            return await nonblocking_questions.answer_nonblocking_question(
                request_id=question.id,
                responder=inbox.principal.user_id,
                answers={"day": day},
                principal=inbox.principal,
            )
        try:
            decision = await service.answer_decision(inbox, question.id, {"day": day})
        except DecisionConflict:
            return False
        assert decision.answers == {"day": day}
        return True

    async with asyncio.timeout(15):
        won = await asyncio.gather(answer("Friday", "inbox"), answer("Sunday", competitor))
    closed = await service.get_decision(inbox, question.id)
    assert sum(won) == 1
    assert closed.status == "answered"
    assert closed.answers == {"day": "Friday" if won[0] else "Sunday"}
    async with get_async_session() as session:
        assert await session.scalar(sa.select(sa.func.count()).select_from(DecisionRequest)) == 0
        assert await session.scalar(sa.select(sa.func.count()).select_from(ConversationRun)) == 1
        assert await session.scalar(sa.select(sa.func.count()).select_from(PersistenceOutbox)) == 1


@pytest.mark.parametrize("blocked", ["archived", "viewer", "partition", "different_user"])
async def test_inaccessible_chat_has_no_inbox_surface(
    inbox: InboxContext, question: QuestionRequest, blocked: str
) -> None:
    async with get_async_session() as session, session.begin():
        if blocked == "archived":
            await session.execute(sa.update(Conversation).values(archived_at=sa.func.now()))
        elif blocked == "viewer":
            await session.execute(sa.update(ConversationGrant).values(access_level="viewer"))
        elif blocked == "partition":
            await session.execute(sa.update(Conversation).values(scope_partition_key=uuid4().hex))
        else:
            await session.execute(sa.update(NonblockingQuestion).values(user_id=str(uuid4())))
    assert (await service.list_decisions(inbox)).decisions == []
    with pytest.raises(DecisionNotFound):
        await service.answer_decision(inbox, question.id, {})
    async with get_async_session() as session:
        assert await session.scalar(sa.select(NonblockingQuestion.status)) == "pending"


async def test_admission_and_retention_preserve_pending_and_recent_history(
    inbox: InboxContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(DecisionForbidden):
        await service.create_decision(replace(inbox, tenant="different-tenant"), _request())
    monkeypatch.setattr(service, "MAX_PENDING", 2)
    monkeypatch.setattr(service, "MAX_PER_MINUTE", 3)
    pending, _ = await service.create_decision(inbox, _request())
    old, _ = await service.create_decision(inbox, _request())
    with pytest.raises(DecisionLimitExceeded):
        await service.create_decision(inbox, _request())
    withdrawn = await service.withdraw_decision(inbox, old.id)
    assert withdrawn.status == "withdrawn" and withdrawn.answers is None
    last = _request()
    recent, _ = await service.create_decision(inbox, last)
    closed = await service.answer_decision(inbox, recent.id, {})
    with pytest.raises(DecisionLimitExceeded):
        await service.create_decision(inbox, _request())
    assert await service.create_decision(inbox, last) == (closed, False)
    expired = datetime.now(UTC) - timedelta(days=181)
    async with get_async_session() as session, session.begin():
        await session.execute(sa.update(DecisionRequest).values(created_at=expired))
        await session.execute(sa.update(DecisionRequest).where(DecisionRequest.id == old.id).values(closed_at=expired))
    monkeypatch.setattr(settings, "DECISION_INBOX_ENABLED", False)
    assert (await handle_decision_request_reaper(inbox.tenant, {}))["deleted_requests"] == 0
    monkeypatch.setattr(settings, "DECISION_INBOX_ENABLED", True)
    result = await handle_decision_request_reaper(inbox.tenant, {})
    assert result["deleted_requests"] == 1
    assert {item.id for item in (await service.list_decisions(inbox, status="all")).decisions} == {
        pending.id,
        recent.id,
    }


async def test_answer_validation_never_echoes_private_keys_or_values(
    inbox: InboxContext, api_client, caplog: pytest.LogCaptureFixture
) -> None:
    decision, _ = await service.create_decision(inbox, _request())
    private_id = "unknown-" + uuid4().hex
    private_value = "answer-" + uuid4().hex
    async with api_client(principal=inbox.principal) as client:
        for payload in (
            {"answers": {private_id: private_value}},
            {"answers": {private_id: {"unexpected": private_value}}},
            {"answers": {private_id: [private_value, False]}},
            {"answers": {"choice": private_value * 120}},
            {private_id: private_value},
        ):
            error = await client.post(f"{_ROOT}/{decision.id}/answer", json=payload)
            assert private_id not in error.text and private_value not in error.text
            assert (error.status_code, error.json()["code"]) == (400, "decision_request_invalid")
        malformed = await client.post(_ROOT, json={private_id: private_value})
        assert (malformed.status_code, malformed.json()["code"]) == (422, "decision_request_invalid")
        assert private_id not in malformed.text and private_value not in malformed.text
    assert private_id not in caplog.text and private_value not in caplog.text
    assert (await service.get_decision(inbox, decision.id)).status == "pending"


async def test_multi_answer_text_limit_covers_the_whole_selection(
    inbox: InboxContext, question: QuestionRequest
) -> None:
    async with get_async_session() as session, session.begin():
        await session.execute(
            sa.update(NonblockingQuestion).values(
                questions=[
                    {
                        "id": "day",
                        "prompt": "Which dates?",
                        "allow_multiple": True,
                        "options": [{"id": "m", "label": "Monday"}, {"id": "tue", "label": "Tuesday"}],
                    }
                ]
            )
        )
    with pytest.raises(DecisionInvalid):
        await service.answer_decision(inbox, question.id, {"day": ["m", "x" * 4000]})
    for invalid in (["m", "m"], ["m", " m "], ["one", "two"], ["m", "tue", "other", "extra"], ["m"] * 4000):
        with pytest.raises(DecisionInvalid):
            await service.answer_decision(inbox, question.id, {"day": invalid})
    accepted = {"day": ["m", "x" * 3999]}
    assert (await service.answer_decision(inbox, question.id, accepted)).answers == accepted


async def test_replacing_a_turn_retires_its_question_only_after_replacement(
    inbox: InboxContext, question: QuestionRequest
) -> None:
    assert (await service.get_decision(inbox, question.id)).status == "pending"
    async with get_async_session() as session, session.begin():
        session.add(
            ConversationPart(
                id=str(uuid4()),
                part_type="tool_request",
                tool_name="ask_question",
                status="completed",
                seq=1,
                call_id=question.call_id,
                conversation_id=question.conversation_id,
            )
        )
    assert [item.id for item in (await service.list_decisions(inbox)).decisions] == [question.id]
    assert question.conversation_id is not None
    await ConversationPartStore(await get_database()).mark_conversation_parts_replaced(question.conversation_id, 1)
    assert (await service.list_decisions(inbox, status="all")).decisions == []
    with pytest.raises(DecisionNotFound):
        await service.get_decision(inbox, question.id)
    with pytest.raises(DecisionNotFound):
        await service.answer_decision(inbox, question.id, {})
    async with get_async_session() as session:
        assert await session.scalar(sa.select(NonblockingQuestion.status)) == "pending"


async def test_delete_holding_parent_lock_wins_against_inbox_answer(
    inbox: InboxContext, question: QuestionRequest
) -> None:
    assert question.conversation_id is not None
    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks, get_async_session() as session, session.begin():
        await session.execute(
            sa.select(Conversation.id).where(Conversation.id == question.conversation_id).with_for_update()
        )

        async def answer() -> None:
            with pytest.raises(DecisionNotFound):
                await service.answer_decision(inbox, question.id, {})

        tasks.create_task(answer())
        while not await session.scalar(
            sa.text("""
                SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
                  AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))
            """)
        ):
            await session.execute(sa.text("SELECT pg_stat_clear_snapshot()"))
        assert await ConversationService.delete_conversation(question.conversation_id, session=session)


async def test_agent_skip_uses_one_lease_and_projects_the_committed_response(
    inbox: InboxContext,
    question: QuestionRequest,
) -> None:
    engine = (await get_database()).engine.sync_engine
    checkouts = 0

    def capture(*_: Any) -> None:
        nonlocal checkouts
        checkouts += 1

    sa.event.listen(engine, "checkout", capture)
    try:
        result = await service.answer_decision(inbox, question.id, {})
    finally:
        sa.event.remove(engine, "checkout", capture)
    assert checkouts == 1
    assert (result.status, result.answers) == ("skipped", {})
    assert (await service.list_decisions(inbox, status="closed")).decisions == [result]
    async with get_async_session() as session:
        stored = await session.get(NonblockingQuestion, question.id)
        assert stored is not None
        assert (stored.status, stored.answers, stored.responder) == ("answered", {}, inbox.principal.user_id)
