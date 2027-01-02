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

from agentflow_core.agents.nonblocking_questions import create_nonblocking_question
from agentflow_core.app.api_errors import ApiError, api_error_handler, request_validation_error_handler
from agentflow_core.app.endpoints import decision_requests
from agentflow_core.app.middleware.auth import dependencies
from agentflow_core.config.settings import settings
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.migration_models import (
    Agent,
    Conversation,
    ConversationGrant,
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
from agentflow_core.identity.principal import DelegatedActor
from agentflow_core.models.question_models import QuestionItem, QuestionRequest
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
    machine = authenticated_principal_fixture(
        user_id=str(uuid4()), tenant_name=inbox.tenant, principal_type="machine", token_scopes=("agentflow:agent:chat",)
    )
    actor = authenticated_principal_fixture(
        identity=inbox.principal.identity,
        tenant_name=inbox.tenant,
        credential_identity=machine.identity,
        delegated_actor=DelegatedActor(identity=inbox.principal.identity),
        token_scopes=machine.token_scopes,
    )
    current = machine

    async def authenticate(*_args):
        return current

    monkeypatch.setattr(dependencies, "_get_current_principal", authenticate)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        payload = _request().model_dump(mode="json")
        refused = await client.post(_ROOT, json=payload)
        assert (refused.status_code, refused.json()["code"]) == (403, "permission_denied")
        current = actor.model_copy(update={"token_scopes": ()})
        refused = await client.get(_ROOT)
        assert (refused.status_code, refused.json()["code"]) == (403, "delegated_scope_required")
        current = actor
        created = await client.post(_ROOT, json=payload)
        assert created.status_code == 201
        item = created.json()
        assert item["kind"] == "request"
        assert item["questions"] == [_request().question().model_dump()]
        path = f"{_ROOT}/{item['id']}"
        again = await client.post(_ROOT, json=payload)
        assert again.status_code == 200 and again.json() == item
        conflict = await client.post(_ROOT, json={**payload, "title": "Different?"})
        assert (conflict.status_code, conflict.json()["code"]) == (409, "decision_request_conflict")
        current = inbox.principal
        assert (await client.get(_ROOT)).json() == {"decisions": [item], "next_cursor": None}
        invalid = await client.post(f"{path}/answer", json={"answers": {"wrong": "private answer"}})
        assert (invalid.status_code, invalid.json()["code"]) == (400, "decision_request_invalid")
        assert "private answer" not in invalid.text
        skipped = await client.post(f"{path}/answer", json={})
        assert skipped.status_code == 200 and skipped.json()["status"] == "skipped"
        assert (await client.get(path)).json() == skipped.json()
        conflict = await client.post(f"{path}/withdraw")
        assert (conflict.status_code, conflict.json()["code"]) == (409, "decision_request_conflict")
        current = authenticated_principal_fixture(user_id=str(uuid4()), tenant_name=inbox.tenant)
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


async def test_chat_answer_stays_in_chat_and_opens_exactly_one_follow_up(
    inbox: InboxContext, question: QuestionRequest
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
    results = await asyncio.gather(
        *(service.answer_decision(inbox, question.id, {"day": day}) for day in ("Friday", "Sunday")),
        return_exceptions=True,
    )
    closed = await service.get_decision(inbox, question.id)
    assert results.count(closed) == 1
    assert sum(isinstance(value, DecisionConflict) for value in results) == 1
    assert closed.status == "answered"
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
    result = await handle_decision_request_reaper(inbox.tenant, {})
    assert result["deleted_requests"] == 1
    assert {item.id for item in (await service.list_decisions(inbox, status="all")).decisions} == {
        pending.id,
        recent.id,
    }
