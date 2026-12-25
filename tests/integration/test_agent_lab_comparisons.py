"""Advisory comparison receipts survive reload, failures and concurrent idempotent requests."""

import asyncio
import copy
import json
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from agentflow_core.app.agent_lab import agent_lab_comparisons as comparisons
from agentflow_core.app.endpoints import agent_lab_comparisons as routes
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Agent, ConversationPart, ConversationRun
from agentflow_core.utils.canonical_json import sorted_json_sha256
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
async def comparison_world(processing_tenant, monkeypatch):
    owner = authenticated_principal_fixture(user_id="comparison-owner", tenant_name=processing_tenant)
    owner = owner.model_copy(update={"runtime_budget_context": tenant_budget_context(processing_tenant)})
    set_full_context_fixture(None, processing_tenant, owner.user_id, auth_principal=owner)
    parent = await ConversationService.create_conversation(
        owner_user_id=owner.user_id,
        origin_type="agent_lab",
        metadata={"agent_lab": {"candidates": []}},
    )
    key = uuid4()
    evidence = comparisons.ComparisonInput(
        parent.id,
        "comparison-message",
        "Answer the question",
        {
            "private-fast-model": "A correct specific answer",
            "private-slow-model": "A vague answer",
        },
        {"private-fast-model": "response_1", "private-slow-model": "response_2"},
    )
    monkeypatch.setattr(comparisons, "resolve_tenant_model", _resolved_model)
    return SimpleNamespace(owner=owner, parent=parent, key=key, evidence=evidence)


async def _resolved_model(*_args, **_kwargs):
    return SimpleNamespace(model="openai/gpt-5.4", policy=SimpleNamespace(mode="platform"))


class FakeJudge:
    def __init__(self, outcome="agreement"):
        self.calls = []
        self.outcome = outcome
        self.entered = asyncio.Event()
        self.resume = None

    async def create_chat_completion(self, **kwargs):
        self.calls.append(copy.deepcopy(kwargs))
        self.entered.set()
        if self.resume is not None:
            await self.resume.wait()
        if self.outcome == "failure" and len(self.calls) == 2:
            raise RuntimeError("Provider unavailable")
        inputs = json.loads(kwargs["messages"][1]["content"])
        winner = next(item["label"] for item in inputs["answers"] if item["answer"] == "A correct specific answer")
        if self.outcome == "disagreement":
            winner = "answer_1"
        if self.outcome == "tie":
            winner = None
        return SimpleNamespace(
            model="provider-resolved-version",
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps({"winner": winner, "reason": "Compared the answer substance"})
                    )
                )
            ],
        )


@pytest.mark.parametrize("outcome", ["agreement", "disagreement", "tie", "failure"])
async def test_comparison_blinds_metadata_persists_both_orders_and_never_replays_paid_calls(
    comparison_world,
    monkeypatch,
    outcome,
):
    world = comparison_world
    judge = FakeJudge(outcome)
    monkeypatch.setattr(comparisons, "get_llm_service", lambda: judge)
    result = await comparisons.compare_answers(world.evidence, principal=world.owner, idempotency_key=world.key)
    assert len(judge.calls) == 2
    first, second = [json.loads(call["messages"][1]["content"]) for call in judge.calls]
    assert list(reversed([item["answer"] for item in first["answers"]])) == [
        item["answer"] for item in second["answers"]
    ]
    for call in judge.calls:
        serialized = json.dumps(call["messages"])
        assert "private-fast-model" not in serialized and "private-slow-model" not in serialized
        assert set(json.loads(call["messages"][1]["content"])) == {"request", "answers"}
        assert call["context"].agent_id is None
        assert call["context"].conversation_id == world.parent.id
    assert result.outcome == ("failed" if outcome == "failure" else outcome)
    assert result.winner_candidate_id == ("private-fast-model" if outcome == "agreement" else None)
    assert result.model_id == "openai/gpt-5.4"
    assert result.sides[0].response_model == "provider-resolved-version"
    saved = await comparisons.read_receipt(world.parent.id, result.id)
    assert saved == result
    part = await ConversationService.get_conversation_part(result.id, conversation_id=world.parent.id)
    assert json.loads(part.content)["evidence"]["answers"] == world.evidence.answers
    assert part.extra_metadata["show_in_history"] is False
    assert await comparisons.compare_answers(world.evidence, principal=world.owner, idempotency_key=world.key) == result
    assert len(judge.calls) == 2
    if outcome == "failure":
        assert result.sides[0].status == "completed" and result.sides[1].status == "running"
    changed = comparisons.ComparisonInput(
        world.parent.id,
        world.evidence.message_id,
        "Different prompt",
        world.evidence.answers,
        world.evidence.response_ids,
    )
    with pytest.raises(ValueError, match="changed answers"):
        await comparisons.compare_answers(changed, principal=world.owner, idempotency_key=world.key)
    assert len(judge.calls) == 2


async def test_concurrent_replay_returns_saved_single_side_without_another_dispatch(comparison_world, monkeypatch):
    world = comparison_world
    judge = FakeJudge()
    judge.resume = asyncio.Event()
    monkeypatch.setattr(comparisons, "get_llm_service", lambda: judge)
    task = asyncio.create_task(
        comparisons.compare_answers(world.evidence, principal=world.owner, idempotency_key=world.key)
    )
    try:
        await asyncio.wait_for(judge.entered.wait(), 10)
        pending = await comparisons.compare_answers(world.evidence, principal=world.owner, idempotency_key=world.key)
        assert pending.status == "pending" and pending.sides[0].status == "running"
        assert pending.winner_candidate_id is None
        assert len(judge.calls) == 1
        judge.resume.set()
        result = await asyncio.wait_for(task, 10)
        assert result.outcome == "agreement" and len(judge.calls) == 2
    finally:
        judge.resume.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_model_resolution_failure_is_durable_and_same_key_never_tries_again(comparison_world, monkeypatch):
    world = comparison_world
    calls = []

    async def unavailable(*_args, **_kwargs):
        calls.append(True)
        raise ValueError("Model is unavailable")

    monkeypatch.setattr(comparisons, "resolve_tenant_model", unavailable)
    result = await comparisons.compare_answers(world.evidence, principal=world.owner, idempotency_key=world.key)
    assert result.status == "failed" and result.model_id is None and result.winner_candidate_id is None
    assert await comparisons.read_receipt(world.parent.id, result.id) == result
    assert await comparisons.compare_answers(world.evidence, principal=world.owner, idempotency_key=world.key) == result
    assert len(calls) == 1


async def test_http_comparison_requires_explicit_consent_authorized_session_and_persisted_answers(
    comparison_world,
    monkeypatch,
):
    world = comparison_world
    db = await get_database()
    candidates, responses = [], []
    agent_ids = [uuid4().hex for _ in world.evidence.answers]
    async with db.async_session_factory() as session:
        session.add_all([Agent(id=agent_id, name=agent_id, is_system_agent=False) for agent_id in agent_ids])
        await session.commit()
    for index, (agent_id, text) in enumerate(zip(agent_ids, world.evidence.answers.values(), strict=True)):
        child = await ConversationService.create_conversation(
            owner_user_id=world.owner.user_id,
            agent_id=agent_id,
            origin_type="agent_lab",
            metadata={"agent_lab": {"experiment_id": world.parent.id, "candidate_id": f"candidate_{index}"}},
        )
        message_id, root_id = f"input_{index}", f"root_{index}"
        candidates.append(
            {
                "id": f"candidate_{index}",
                "agent_id": agent_id,
                "kind": "agent",
                "name": agent_id,
                "display_name": f"Private identity {index}",
                "conversation_id": child.id,
            }
        )
        responses.append({"candidate_id": f"candidate_{index}", "message_id": message_id, "recommended": index == 1})
        async with db.async_session_factory() as session:
            session.add(
                ConversationRun(
                    id=f"run_{index}",
                    conversation_id=child.id,
                    message_id=message_id,
                    root_call_id=root_id,
                    status="completed",
                    user_id=world.owner.user_id,
                )
            )
            session.add(
                ConversationPart(
                    id=f"text_{index}",
                    conversation_id=child.id,
                    part_type="agent_text",
                    seq=1,
                    call_id=root_id,
                    root_call_id=root_id,
                    content=text,
                    extra_metadata={},
                )
            )
            await session.commit()
    await ConversationService.update_conversation(world.parent.id, metadata={"agent_lab": {"candidates": candidates}})
    await SystemEventStore.add_system_event_part(
        world.parent.id,
        "Answer the question",
        world.evidence.message_id,
        extra_metadata={"agent_lab_event": "message", "responses": responses},
    )
    judge = FakeJudge()
    monkeypatch.setattr(comparisons, "get_llm_service", lambda: judge)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_current_principal] = lambda: world.owner
    path = f"/agent-lab/sessions/{world.parent.id}/messages/{world.evidence.message_id}/comparisons"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for body in ({}, {"consent_to_model_calls": False}, {"consent_to_model_calls": 1}):
            denied = await client.post(path, json=body, headers={"Idempotency-Key": str(world.key)})
            assert denied.status_code == 422
        assert judge.calls == []
        outsider = authenticated_principal_fixture(user_id="comparison-outsider", tenant_name=world.owner.tenant_name)
        app.dependency_overrides[routes.get_current_principal] = lambda: outsider
        denied = await client.post(
            path, json={"consent_to_model_calls": True}, headers={"Idempotency-Key": str(world.key)}
        )
        assert denied.status_code in {403, 404}
        assert judge.calls == []
        app.dependency_overrides[routes.get_current_principal] = lambda: world.owner
        result = await client.post(
            path, json={"consent_to_model_calls": True}, headers={"Idempotency-Key": str(world.key)}
        )
        assert result.status_code == 200, result.text
        assert result.json()["winner_candidate_id"] == "candidate_0"
        loaded = await client.get(f"/agent-lab/sessions/{world.parent.id}/comparisons")
        assert loaded.status_code == 200 and loaded.json()["receipts"] == [result.json()]
    stored = await ConversationService.get_conversation_part(world.evidence.message_id, conversation_id=world.parent.id)
    assert stored.extra_metadata["responses"] == responses  # human marking was never changed
    async with db.async_session_factory() as session:
        assert (
            len(
                (
                    await session.execute(
                        select(ConversationPart).where(
                            ConversationPart.conversation_id == world.parent.id, ConversationPart.id.like("labjudge_%")
                        )
                    )
                )
                .scalars()
                .all()
            )
            == 1
        )


async def test_receipt_identity_collision_cannot_overwrite_another_conversation(comparison_world, monkeypatch):
    world = comparison_world
    receipt_id = "labjudge_" + sorted_json_sha256([world.parent.id, world.evidence.message_id, str(world.key)])
    other = await ConversationService.create_conversation(owner_user_id=world.owner.user_id)
    await ConversationService.add_user_message_part(
        other.id,
        "Keep this original message",
        seq=1,
        part_id=receipt_id,
    )
    judge = FakeJudge()
    monkeypatch.setattr(comparisons, "get_llm_service", lambda: judge)
    with pytest.raises(ValueError, match="identifier conflicts"):
        await comparisons.compare_answers(world.evidence, principal=world.owner, idempotency_key=world.key)
    saved = await ConversationService.get_conversation_part(receipt_id, conversation_id=other.id)
    assert saved.content == "Keep this original message" and saved.part_type == "user"
    assert judge.calls == []


async def test_cancellation_after_first_side_never_publishes_a_recommendation_or_restarts_it(
    comparison_world, monkeypatch
):
    world = comparison_world
    second_entered = asyncio.Event()
    judge = FakeJudge()
    original_call = judge.create_chat_completion

    async def interrupted_call(**kwargs):
        if judge.calls:
            second_entered.set()
            await asyncio.Event().wait()
        return await original_call(**kwargs)

    monkeypatch.setattr(
        comparisons, "get_llm_service", lambda: SimpleNamespace(create_chat_completion=interrupted_call)
    )
    task = asyncio.create_task(
        comparisons.compare_answers(world.evidence, principal=world.owner, idempotency_key=world.key)
    )
    await asyncio.wait_for(second_entered.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    replayed = await comparisons.compare_answers(world.evidence, principal=world.owner, idempotency_key=world.key)
    assert replayed.status == "failed" and replayed.winner_candidate_id is None
    assert replayed.sides[0].status == "completed"
    assert replayed.error_type == "CancelledError"
    assert len(judge.calls) == 1


@pytest.mark.parametrize("candidate_count", [3, 5])
async def test_odd_candidate_counts_move_every_answer_to_another_position(
    comparison_world, monkeypatch, candidate_count
):
    world = comparison_world
    answers = {
        **world.evidence.answers,
        **{f"additional_{index}": f"Alternative {index}" for index in range(candidate_count - 2)},
    }
    evidence = comparisons.ComparisonInput(
        world.parent.id,
        "odd-comparison",
        "Answer the question",
        answers,
        {candidate: f"response-{candidate}" for candidate in answers},
    )
    judge = FakeJudge("disagreement")
    monkeypatch.setattr(comparisons, "get_llm_service", lambda: judge)
    result = await comparisons.compare_answers(evidence, principal=world.owner, idempotency_key=uuid4())
    first, second = result.sides
    assert all(left != right for left, right in zip(first.candidate_order, second.candidate_order, strict=True))
    assert result.outcome == "disagreement" and result.winner_candidate_id is None
