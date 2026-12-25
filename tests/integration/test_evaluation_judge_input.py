"""PostgreSQL coverage for what the evaluation judge is shown about a candidate's conversation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import delete, text

from agentflow_core.app.conversations.conversation_trace_service import get_conversation_trace
from agentflow_core.app.endpoints import evals as evals_endpoint
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.batch import job_store
from agentflow_core.batch.job_store import mark_completed, mark_processing
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import close_database, get_database, set_current_tenant
from agentflow_core.database.migration_models import Agent, Conversation
from agentflow_core.evals.actor import eval_actor_email, eval_actor_name
from agentflow_core.evals.datasets import EvaluationQuestionInput, QuestionTurn
from agentflow_core.evals.environment_registry import eval_environment_registry
from agentflow_core.evals.environments import EvalEnvironmentContribution
from agentflow_core.evals.judge_input import JUDGE_SECTION_HEADINGS, curated_judge_trace
from agentflow_core.evals.question_set_persistence import EvaluationQuestionSetInput
from agentflow_core.evals.reference import CORE_EVAL_REFERENCE_DATETIME
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.execution_contract import build_execution_part_id, build_execution_response_part_id
from agentflow_core.utils.datetime_utils import as_utc_aware
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.api.canonical_usage_columns import (
    CANONICAL_USAGE_COLUMNS_SQL,
    CANONICAL_USAGE_VALUES_SQL,
    canonical_usage_params,
    seed_settled_reporting_attempt,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


async def test_judge_sees_the_candidates_artifacts_and_the_eval_user_reference_time_and_entity_aliases(
    monkeypatch,
    request: pytest.FixtureRequest,
    tmp_path,
) -> None:
    """Defects: a candidate that answered with a draft-email artifact was failed for "no subject or body", because
    the judge saw only the artifact marker and never the persisted artifact; a correct "you own this account" or
    "next week" was failed because the judge knew neither the eval user the candidate acted for nor the eval
    reference time it treated as now; and a correct "Sarah Chen at Adams Group" citing the account UUID the
    environment handed out was failed as "b9413571-… instead of the expected acc-adams-001" (run
    eval_f13c5bea50c347a99b93ad39) because the judge had no table of the environment's aliases for a record."""
    tenant = os.environ["TENANT"]
    environment_root = tmp_path / "judge_aliases"
    environment_root.mkdir()
    (environment_root / "ENVIRONMENT.json").write_text(
        json.dumps(
            {
                "format_version": 2,
                "eval_environment": "judge_aliases",
                "initial_state": {
                    "accounts": {"acc-adams-001": {"name": "Adams Group"}},
                    "injected_core_memories": ["The team's shorthand for a handoff is Relay."],
                    "memories": ["Private lookup-only record"],
                },
                "interactions": [],
            }
        ),
        encoding="utf-8",
    )
    saved_environments = eval_environment_registry.snapshot()
    request.addfinalizer(lambda: eval_environment_registry.restore(saved_environments))
    eval_environment_registry.register(
        EvalEnvironmentContribution(
            name="judge_aliases",
            environment_root=environment_root,
            reference_guidance=eval_environment_registry.require("generic").reference_guidance,
        )
    )
    set_current_tenant(tenant)
    await close_database()
    database = await get_database()
    agent_id = f"eval-source-{uuid4().hex}"
    async with database.async_session_factory() as session, session.begin():
        session.add(
            Agent(id=agent_id, name=agent_id, is_system_agent=False, llm_config={"model": "openai/gpt-5.4-mini"})
        )
    owner_user_id = canonical_test_user_id(f"eval-judge-input-{uuid4().hex}")
    principal = authenticated_principal_fixture(user_id=owner_user_id, tenant_name=tenant)
    conversation_ids: list[str] = []
    artifact_ids_by_question: dict[str, str] = {}
    judge_messages: list[str] = []
    question_set_ids: list[str] = []

    async def provider_chat(*, request, id, evaluation, **_kwargs):  # noqa: A002
        conversation_id = f"conv_{uuid4().hex[:12]}"
        conversation_ids.append(conversation_id)
        async with database.async_session_factory() as session, session.begin():
            session.add(
                Conversation(
                    id=conversation_id,
                    owner_user_id=owner_user_id,
                    title=request.title,
                    extra_metadata={},
                    origin_type="experiment",
                    origin_id=evaluation.experiment_id,
                )
            )
        if request.response_format is not None:
            judge_messages.append(request.message)
            answer = (
                '{"verdict":"pass","reason":"The draft covers the Q2 review.",'
                '"turns":[{"turn":1,"verdict":"pass","reason":"The draft covers the Q2 review."}]}'
            )
        else:
            artifact = await ArtifactService.create_artifact(
                conversation_id=conversation_id,
                artifact_type="draft_email",
                content={
                    "to": "john.carter@example.com",
                    "subject": "Q2 review next week",
                    "body": "Hi John,\n\nCan we hold the Q2 review next Tuesday?\n\nAlex",
                },
                created_by_part_id=f"msg_{uuid4().hex[:12]}",
                validate_content=False,
            )
            artifact_ids_by_question[request.message] = artifact.id
            answer = (
                "Here is the draft.\n\n"
                f'<artifact-marker type="draft_email" id="{artifact.id}" stream_status="complete" '
                'has_renderable_payload="true" />'
            )
        return {"conversation_id": conversation_id, "assistant_message": answer, "run_status": "completed"}

    judge_model = "openai/gpt-5.4-mini"
    registry = SimpleNamespace(
        get_agents_by_id=AsyncMock(return_value=SimpleNamespace(errors_by_id={}, agents_by_id={agent_id: object()})),
        get_agent_by_name=AsyncMock(
            return_value=SimpleNamespace(
                _db_agent_id="judge-agent", config=SimpleNamespace(llm_config={"model": judge_model})
            )
        ),
    )
    monkeypatch.setattr(evals_endpoint, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(evals_endpoint, "execute_agent_chat", provider_chat)
    app = FastAPI()
    app.include_router(evals_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[evals_endpoint.get_current_principal] = lambda: principal

    try:
        core_question = "Draft an email to john.carter@example.com about the Q2 review meeting next week."
        for question, eval_environment in (
            (core_question, "judge_aliases"),
            (f"Without an environment: {core_question}", None),
        ):
            question_set_ids.append(
                await EvaluationRunService.create_question_set(
                    owner_user_id=owner_user_id,
                    question_set=EvaluationQuestionSetInput(
                        name=question,
                        questions=[
                            EvaluationQuestionInput(
                                turns=[
                                    QuestionTurn(
                                        question=question,
                                        expected_answer=(
                                            "A draft email to John Carter about the Q2 review meeting next week."
                                        ),
                                    )
                                ]
                            )
                        ],
                        eval_environment=eval_environment,
                    ),
                )
            )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post(
                "/api/v1/evals/runs",
                headers={"Idempotency-Key": f"judge-input-{uuid4().hex}"},
                json={
                    "question_set_ids": question_set_ids,
                    "agent_id": agent_id,
                    "candidates": [{"model_id": judge_model, "reasoning": {"mode": "omitted"}}],
                },
            )
            assert created.status_code == 202, created.text
            run_id = created.json()["id"]
            run = await EvaluationRunService.get_run(run_id=run_id)
            assert run is not None and run.active_job_id
            ownership = await mark_processing(run.active_job_id)
            assert ownership is not None
            await evals_endpoint.execute_evaluation_run(
                run_id=run_id,
                current_user=principal,
                pending_items=await job_store.get_pending_items(run.active_job_id, limit=10),
                ownership=ownership,
            )
            assert await mark_completed(ownership)

        finished = await EvaluationRunService.get_run(run_id=run_id)
        assert len(judge_messages) == 2, [
            (attempt.status, attempt.error)
            for question in finished.questions
            for attempt in question.candidate_attempts
        ]
        sections_by_environment = {}
        for message in judge_messages:
            lines = message.split("\n")
            sections = {
                heading: json.loads(lines[lines.index(f"## {heading}") + 1])
                for heading in ("Context", JUDGE_SECTION_HEADINGS[-1])
            }
            sections_by_environment[sections["Context"]["eval_environment"]] = sections
        core, no_environment = sections_by_environment["judge_aliases"], sections_by_environment[None]
        persisted = await ArtifactService.get_artifact(artifact_ids_by_question[core_question])
        assert persisted is not None
        assert core[JUDGE_SECTION_HEADINGS[-1]]["events"] == [
            {"kind": "user_message", "turn": 1, "text": core_question},
        ]
        assert core[JUDGE_SECTION_HEADINGS[-1]]["artifacts"] == [
            {"kind": "artifact", "id": persisted.id, "type": persisted.artifact_type, "content": persisted.content},
        ]
        assert (core["Context"]["eval_user"], core["Context"]["eval_reference_datetime"]) == (
            {"name": eval_actor_name(), "email": eval_actor_email()},
            CORE_EVAL_REFERENCE_DATETIME.isoformat(),
        )
        # The UUID the environment hands candidates for Adams Group (run eval_f13c5bea50c347a99b93ad39).
        assert core["Context"]["entity_aliases"]["acc-adams-001"] == "b9413571-3409-407d-a1fc-3cf11087abef"
        assert core["Context"]["injected_core_memories"] == ["The team's shorthand for a handoff is Relay."]
        assert "Private lookup-only record" not in json.dumps(core)
        assert no_environment["Context"]["injected_core_memories"] is None
        assert no_environment["Context"]["entity_aliases"] is None
    finally:
        async with database.async_session_factory() as session, session.begin():
            await session.execute(delete(Agent).where(Agent.id == agent_id))
            await session.execute(
                text("DELETE FROM batch_jobs WHERE created_by_user_id = :owner"), {"owner": owner_user_id}
            )
            await session.execute(
                text("DELETE FROM evaluation_runs WHERE owner_user_id = :owner"), {"owner": owner_user_id}
            )
            if conversation_ids:
                await session.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
            for question_set_id in question_set_ids:
                await session.execute(
                    text("DELETE FROM evaluation_question_sets WHERE id = :question_set_id"),
                    {"question_set_id": question_set_id},
                )
        await close_database()
        set_current_tenant(None)


async def test_judge_trace_shows_the_delegation_and_only_the_root_agents_final_response() -> None:
    """Defect: a MainAgent that delegated to RecordsAgent showed the judge the sub-agent's tool call as its own, no
    event saying RecordsAgent was called or what it was asked, and two final responses (the sub-agent's and the
    MainAgent's), so the judge could not tell which text was the answer."""
    tenant = os.environ["TENANT"]
    set_current_tenant(tenant)
    await close_database()
    database = await get_database()
    conversation_id = f"conv_{uuid4().hex[:12]}"
    # Provider-style call ids that repeat across conversations; request rows are keyed per conversation.
    root_call_id, sub_agent_call_id, tool_call_id = "MainAgent_0", "RecordsAgent_0", "get_account_information_0"
    child_answer = "Acme Corp (acc-acme-001) is owned by Alex Morgan."
    try:
        async with database.async_session_factory() as session, session.begin():
            session.add(
                Conversation(
                    id=conversation_id,
                    origin_type="user_chat",
                    owner_user_id=canonical_test_user_id(f"eval-judge-trace-{uuid4().hex}"),
                    title="Delegated candidate",
                    extra_metadata={},
                )
            )
            started = datetime.now(UTC)
            for index, (call_id, agent_name, cost) in enumerate(
                (
                    (root_call_id, "MainAgent", "0.01"),
                    (sub_agent_call_id, "RecordsAgent", "0.02"),
                    (sub_agent_call_id, "RecordsAgent", "0.03"),
                    (root_call_id, "MainAgent", "0.04"),
                )
            ):
                created_at = started + timedelta(seconds=index)
                event_key = f"judge-trace-{uuid4().hex}"
                charge = canonical_usage_params(tenant_name=tenant, created_at=created_at, total_cost_usd=cost)
                await seed_settled_reporting_attempt(
                    session,
                    key=event_key,
                    digest=charge["usage_event_digest"],
                    tenant=tenant,
                    subject=charge["budget_subject_key"],
                    period=charge["budget_period_start"],
                    provider="openai",
                    model="openai/gpt-5.4-mini",
                    total=Decimal(cost),
                )
                await session.execute(
                    text(
                        f"""
                        INSERT INTO llm_usage_events (
                            created_at, tenant_name, principal_type, provider, model_name, input_cost_usd,
                            total_cost_usd, pricing_version, success, usage_event_key, conversation_id, call_id,
                            agent_name, duration_ms, {CANONICAL_USAGE_COLUMNS_SQL}
                        ) VALUES (
                            :created_at, :tenant_name, 'system', 'openai', 'openai/gpt-5.4-mini', :total_cost_usd,
                            :total_cost_usd, 'test-v1', true, :usage_event_key, :conversation_id, :call_id, :agent_name,
                            500, {CANONICAL_USAGE_VALUES_SQL}
                        )
                        """
                    ),
                    {
                        "created_at": created_at,
                        "tenant_name": tenant,
                        "total_cost_usd": cost,
                        "usage_event_key": event_key,
                        "conversation_id": conversation_id,
                        "call_id": call_id,
                        "agent_name": agent_name,
                        **charge,
                    },
                )
        # This reader consumes an already completed candidate transcript, not a live producer.
        part_time = as_utc_aware(started)
        child_request_id = build_execution_part_id(conversation_id, sub_agent_call_id)
        tool_request_id = build_execution_part_id(conversation_id, tool_call_id)
        await insert_historical_conversation_parts(
            ConversationPartData(
                id=f"seg_{uuid4().hex}",
                conversation_id=conversation_id,
                part_type="agent_text",
                seq=50,
                call_id=root_call_id,
                root_call_id=root_call_id,
                content="Let me ask RecordsAgent.",
                started_at=part_time,
            ),
            ConversationPartData(
                id=child_request_id,
                conversation_id=conversation_id,
                part_type="sub_agent_request",
                seq=69,
                call_id=sub_agent_call_id,
                parent_call_id=root_call_id,
                root_call_id=root_call_id,
                tool_name="RecordsAgent",
                input_data={"message": "Look up the Acme Corp account.", "blocking": True},
                status="completed",
                started_at=part_time,
                completed_at=part_time,
            ),
            ConversationPartData(
                id=tool_request_id,
                conversation_id=conversation_id,
                part_type="tool_request",
                seq=65661,
                call_id=tool_call_id,
                parent_call_id=sub_agent_call_id,
                root_call_id=root_call_id,
                tool_name="get_account_information",
                input_data={"account_id": "acc-acme-001"},
                status="completed",
                started_at=part_time,
                completed_at=part_time,
            ),
            ConversationPartData(
                id=f"seg_{uuid4().hex}",
                conversation_id=conversation_id,
                part_type="agent_text",
                seq=65758,
                call_id=sub_agent_call_id,
                parent_call_id=sub_agent_call_id,
                root_call_id=root_call_id,
                content=child_answer,
                started_at=part_time,
                extra_metadata={"final_response": True},
            ),
            ConversationPartData(
                id=build_execution_response_part_id(tool_request_id),
                conversation_id=conversation_id,
                part_type="tool_response",
                seq=131072,
                call_id=tool_call_id,
                parent_call_id=sub_agent_call_id,
                root_call_id=root_call_id,
                tool_name="get_account_information",
                status="completed",
                output_data={"account": {"id": "acc-acme-001", "owner": "Alex Morgan"}},
                started_at=part_time,
                completed_at=part_time,
            ),
            ConversationPartData(
                id=build_execution_response_part_id(child_request_id),
                conversation_id=conversation_id,
                part_type="sub_agent_response",
                seq=131080,
                call_id=sub_agent_call_id,
                parent_call_id=root_call_id,
                root_call_id=root_call_id,
                tool_name="RecordsAgent",
                status="completed",
                output_data={"type": "string", "result": child_answer},
                started_at=part_time,
                completed_at=part_time,
            ),
            ConversationPartData(
                id=f"seg_{uuid4().hex}",
                conversation_id=conversation_id,
                part_type="agent_text",
                seq=131345,
                call_id=root_call_id,
                root_call_id=root_call_id,
                content="Acme Corp is owned by Alex Morgan.",
                started_at=part_time,
                extra_metadata={"final_response": True},
            ),
        )

        focused = await get_conversation_trace(conversation_id, call_ids=[root_call_id], min_seq=49, max_seq=50)
        assert [call["call_id"] for call in focused["calls"]] == [root_call_id, root_call_id]
        assert [(part["seq"], part["content"]) for call in focused["calls"] for part in call["child_parts"]] == [
            (50, "Let me ask RecordsAgent.")
        ]
        trace = curated_judge_trace(await get_conversation_trace(conversation_id), [], ["Who owns Acme Corp?"])

        events = [{key: value for key, value in event.items() if key != "duration_ms"} for event in trace["events"]]
        assert events == [
            {"kind": "user_message", "turn": 1, "text": "Who owns Acme Corp?"},
            {"kind": "assistant_message", "agent": "MainAgent", "text": "Let me ask RecordsAgent."},
            {
                "kind": "sub_agent_request",
                "agent": "MainAgent",
                "sub_agent": "RecordsAgent",
                "message": "Look up the Acme Corp account.",
            },
            {
                "kind": "tool_request",
                "agent": "RecordsAgent",
                "tool": "get_account_information",
                "arguments": {"account_id": "acc-acme-001"},
            },
            {
                "kind": "tool_response",
                "agent": "RecordsAgent",
                "tool": "get_account_information",
                "status": "completed",
                "result": {"account": {"id": "acc-acme-001", "owner": "Alex Morgan"}},
                "error": None,
            },
            {
                "kind": "sub_agent_response",
                "agent": "MainAgent",
                "sub_agent": "RecordsAgent",
                "status": "completed",
                "result": {"type": "string", "result": child_answer},
                "error": None,
                "cost_usd": "0.05",
            },
            {"kind": "final_response", "agent": "MainAgent", "text": "Acme Corp is owned by Alex Morgan."},
        ]
        assert trace["totals"]["cost_usd"] == "0.1"
    finally:
        async with database.async_session_factory() as session, session.begin():
            await session.execute(delete(Conversation).where(Conversation.id == conversation_id))
        await close_database()
        set_current_tenant(None)
