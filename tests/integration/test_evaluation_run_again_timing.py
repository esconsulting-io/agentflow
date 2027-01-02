"""Frozen run reuse and approval waits use real persisted evidence, without provider calls."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
from uuid import uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy import delete, update

from agentflow_core.app.endpoints.eval_run_again import run_again_configurations, run_again_questions
from agentflow_core.database.connection import get_async_session
from agentflow_core.database.migration_models import (
    BatchJob,
    Conversation,
    ConversationPart,
    ConversationRun,
    EvaluationCandidateAttempt,
    EvaluationRun,
    ExecutionMetric,
)
from agentflow_core.evals.datasets import EvaluationQuestionInput, QuestionTurn
from agentflow_core.evals.question_set_persistence import EvaluationQuestionSetInput
from agentflow_core.evals.run_models import EvaluationModelConfig
from agentflow_core.evals.run_requests import EvaluationRunCreateRequest
from agentflow_core.evals.tool_behavior import EvaluationToolMock
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.llm.reasoning import ReasoningConfig
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_run_again_preserves_frozen_inputs_and_reports_union_of_approval_waits(requires_database):
    principal = authenticated_principal_fixture(user_id=f"run-again-{uuid4().hex}", tenant_name=os.environ["TENANT"])
    config = EvaluationModelConfig(
        model_id="openai/gpt-5.4-mini",
        reasoning=ReasoningConfig(mode="effort", effort="low"),
        request_overrides={"temperature": 1, "max_tokens": 2048},
    )
    question = EvaluationQuestionInput(
        turns=[QuestionTurn(question="Read the ticket", expected_answer="Must mention the open issue")],
        tool_mocks=[
            EvaluationToolMock(
                tool_id="test-ticket", tool_name="read_ticket", contract_hash="a" * 64, response={"title": "Open issue"}
            )
        ],
    )
    set_id = await EvaluationRunService.create_question_set(
        owner_user_id=principal.user_id,
        question_set=EvaluationQuestionSetInput(name="Run again regression", questions=[question]),
    )
    args = {
        "question_set_ids": [set_id],
        "agent_id": "test-agent",
        "candidates": [config],
        "judge_agent_id": "test-judge",
        "judge": config,
        "execution_principal": principal,
    }
    run_ids = []
    conversation_id = f"conv_{uuid4().hex}"
    try:
        source_id = await EvaluationRunService.create_run(**args, idempotency_key=uuid4().hex)
        run_ids.append(source_id)
        source = await EvaluationRunService.get_run(run_id=source_id)
        await EvaluationRunService.delete_question_set(question_set_id=set_id)
        request = EvaluationRunCreateRequest(
            source_run_id=source_id,
            question_set_ids=[set_id],
            agent_id="test-agent",
            candidates=[
                {
                    "model_id": config.model_id,
                    "reasoning": {"mode": "effort", "effort": "high"},
                    "source_candidate_position": 0,
                }
            ],
            max_cost_usd="1.50",
        )
        _, _, frozen = await run_again_questions(request)
        assert frozen == [question.model_copy(update={"tool_effects_mode": "isolated"})]
        configurations, judge_overrides, lineage, saved_configuration = await run_again_configurations(request)
        assert lineage is None
        assert saved_configuration is None
        assert configurations[0].request_overrides == config.request_overrides
        assert configurations[0].reasoning.effort == "high"
        assert judge_overrides == config.request_overrides
        assert (await run_again_questions(request.model_copy(update={"use_current_question_sets": True})))[2] is None
        with pytest.raises(HTTPException, match="source configuration"):
            await run_again_configurations(request.model_copy(update={"agent_id": "another-agent"}))

        new_id = await EvaluationRunService.create_run(
            **{**args, "candidates": configurations},
            snapshot_questions=frozen,
            max_cost_usd=Decimal(request.max_cost_usd),
            idempotency_key=uuid4().hex,
        )
        run_ids.append(new_id)
        copied = await EvaluationRunService.get_run(run_id=new_id)
        assert new_id != source_id and copied.max_cost_usd == Decimal("1.50")
        assert copied.questions[0].tool_mocks == source.questions[0].tool_mocks
        assert copied.questions[0].turns == source.questions[0].turns
        assert copied.questions[0].candidate_attempts[0].request_overrides == config.request_overrides
        unchanged = await EvaluationRunService.get_run(run_id=source_id)
        assert unchanged.max_cost_usd is None and unchanged.status == "queued"
        with pytest.raises(HTTPException, match="Choose the original"):
            await run_again_questions(request.model_copy(update={"question_set_ids": ["different-set"]}))

        # Two overlapping gates [0,200s] and [100,240s] wait 240s, not 340s.
        start = datetime(2026, 10, 17, 12, tzinfo=timezone.utc)
        root = f"root_{uuid4().hex}"
        async with get_async_session() as session, session.begin():
            session.add(Conversation(id=conversation_id, origin_type="user_chat", owner_user_id=principal.user_id))
            await session.flush()
            session.add(
                ConversationRun(
                    id=f"cr_{uuid4().hex}",
                    conversation_id=conversation_id,
                    root_call_id=root,
                    user_id=principal.user_id,
                    status="completed",
                    started_at=start,
                    completed_at=start + timedelta(seconds=242.6),
                )
            )
            session.add(
                ExecutionMetric(
                    id=f"metric_{uuid4().hex}",
                    conversation_id=conversation_id,
                    call_id=root,
                    execution_type="agent",
                    duration_ms=242600,
                    total_tokens=10,
                    success=True,
                )
            )
            for index, (requested, approved) in enumerate([(0, 200), (100, 240)]):
                session.add(
                    ConversationPart(
                        id=f"part_{uuid4().hex}",
                        conversation_id=conversation_id,
                        seq=index,
                        part_type="tool_request",
                        root_call_id=root,
                        call_id=f"tool-{index}",
                        started_at=start + timedelta(seconds=approved),
                        completed_at=start + timedelta(seconds=approved + 1),
                        duration_ms=1000,
                        extra_metadata={
                            "approval_requested_at": (start + timedelta(seconds=requested)).isoformat(),
                            "approval_wait_ms": (approved - requested) * 1000,
                        },
                    )
                )
            await session.execute(
                update(EvaluationCandidateAttempt)
                .where(EvaluationCandidateAttempt.id == source.questions[0].candidate_attempts[0].id)
                .values(status="completed", conversation_id=conversation_id)
            )
        metrics = await EvaluationRunService.get_attempt_metrics(source_id)
        actual = metrics[source.questions[0].candidate_attempts[0].id]
        assert actual.execution_time.value == pytest.approx(2.6)
        assert actual.approval_wait.value == 240
        assert actual.waiting_for_user is False
        async with get_async_session() as session, session.begin():
            await session.execute(
                update(ConversationRun)
                .where(ConversationRun.conversation_id == conversation_id)
                .values(status="waiting_for_user", completed_at=None)
            )
        waiting = await EvaluationRunService.get_attempt_metrics(source_id)
        assert waiting[source.questions[0].candidate_attempts[0].id].waiting_for_user is True
        async with get_async_session() as session, session.begin():
            await session.execute(
                update(ConversationRun)
                .where(ConversationRun.conversation_id == conversation_id)
                .values(status="completed", completed_at=start + timedelta(seconds=242.6))
            )
        resumed = await EvaluationRunService.get_attempt_metrics(source_id)
        assert resumed[source.questions[0].candidate_attempts[0].id].waiting_for_user is False
        report = (await EvaluationRunService.get_reports([await EvaluationRunService.get_run(run_id=source_id)]))[
            source_id
        ]
        assert report.candidates[0].latency.value == pytest.approx(2.6)
        assert report.questions[0].total_execution_time.value == pytest.approx(2.6)
        # A newer pending retry replaces the completed slot in progress, never in history or spend.
        async with get_async_session() as session, session.begin():
            session.add(
                EvaluationCandidateAttempt(
                    id=f"attempt_{uuid4().hex}",
                    question_id=source.questions[0].id,
                    candidate_position=0,
                    attempt_number=2,
                    status="pending",
                    agent_id="test-agent",
                    model_id=config.model_id,
                    reasoning=config.reasoning.model_dump(mode="json"),
                    request_overrides={},
                )
            )
        listed, _ = await EvaluationRunService.list_runs(limit=100)
        summary = next(item for item in listed if item.id == source_id)
        assert summary.candidate_attempt_count == 1
        assert summary.completed_candidate_attempt_count == 0
        preserved = await EvaluationRunService.get_run(run_id=source_id)
        assert len(preserved.questions[0].candidate_attempts) == 2
        assert preserved.questions[0].candidate_attempts[0].status == "completed"

    finally:
        async with get_async_session() as session, session.begin():
            await session.execute(delete(EvaluationRun).where(EvaluationRun.id.in_(run_ids)))
            await session.execute(delete(BatchJob).where(BatchJob.created_by_user_id == principal.user_id))
            await session.execute(delete(Conversation).where(Conversation.id == conversation_id))
        await EvaluationRunService.delete_question_set(question_set_id=set_id)


async def test_created_agent_handoff_is_read_back_by_origin_without_crossing_experiments(requires_database):
    from agentflow_core.app.endpoints.agent_lab_session_state import _created_agents_for_session
    from agentflow_core.database.migration_models import Agent

    agent_id, experiment_id = str(uuid4()), f"lab-{uuid4().hex}"
    try:
        async with get_async_session() as session, session.begin():
            session.add(
                Agent(
                    id=agent_id,
                    name="Durable handoff",
                    description="Preserved result",
                    extra_metadata={
                        "agent_lab_origin": {"session_id": experiment_id, "candidate_id": "recommendation-1"}
                    },
                )
            )
        created = await _created_agents_for_session(experiment_id)
        assert [item.model_dump() for item in created] == [
            {
                "agent_id": agent_id,
                "name": "Durable handoff",
                "description": "Preserved result",
                "candidate_id": "recommendation-1",
                "source_change": None,
                "initial_configuration_fingerprint": None,
                "validation_run_id": None,
                "validation_candidate_position": None,
                "validation_question_count": None,
                "validation_trials_per_question": None,
            }
        ]
        assert await _created_agents_for_session(experiment_id + "-other") == []
    finally:
        async with get_async_session() as session, session.begin():
            await session.execute(delete(Agent).where(Agent.id == agent_id))
