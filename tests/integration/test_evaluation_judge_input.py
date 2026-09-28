"""PostgreSQL coverage for what the evaluation judge is shown about a candidate's conversation."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import delete, text

from app.endpoints import evals as evals_endpoint
from framework.batch import job_store
from framework.batch.job_store import mark_completed, mark_processing
from framework.database.connection import close_database, get_database, set_current_tenant
from framework.database.migration_models import Conversation
from framework.evals.actor import eval_actor_email, eval_actor_name
from framework.evals.judge_input import JUDGE_SECTION_HEADINGS
from framework.evals.reference import CORE_EVAL_REFERENCE_DATETIME
from framework.services.artifact_service import ArtifactService
from framework.services.evaluation_run_service import (
    EvaluationQuestionInput,
    EvaluationQuestionSetInput,
    EvaluationRunService,
)
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


async def test_judge_sees_the_candidates_artifacts_and_the_eval_user_and_reference_time(monkeypatch) -> None:
    """Defects: a candidate that answered with a draft-email artifact was failed for "no subject or body", because
    the judge saw only the artifact marker and never the persisted artifact; and a correct "you own this account" or
    "next week" was failed because the judge knew neither the eval user the candidate acted for nor the eval
    reference time it treated as now."""
    tenant = os.environ["TENANT"]
    set_current_tenant(tenant)
    await close_database()
    database = await get_database()
    owner_user_id = canonical_test_user_id(f"eval-judge-input-{uuid4().hex}")
    principal = authenticated_principal_fixture(user_id=owner_user_id, tenant_name=tenant)
    conversation_ids: list[str] = []
    artifact_ids: list[str] = []
    judge_messages: list[str] = []
    question_set_id: str | None = None

    async def provider_chat(*, request, id, experiment_id, **_kwargs):  # noqa: A002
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
                    origin_id=experiment_id,
                )
            )
        if request.response_format is not None:
            judge_messages.append(request.message)
            answer = '{"verdict": "pass", "reason": "The draft covers the Q2 review."}'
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
            artifact_ids.append(artifact.id)
            answer = (
                "Here is the draft.\n\n"
                f'<artifact-marker type="draft_email" id="{artifact.id}" stream_status="complete" '
                'has_renderable_payload="true" />'
            )
        return {"conversation_id": conversation_id, "assistant_message": answer, "run_status": "completed"}

    judge_model = "openai/gpt-5.4-mini"
    registry = SimpleNamespace(
        get_agents_by_id=AsyncMock(return_value=SimpleNamespace(errors_by_id={}, agents_by_id={"agent-a": object()})),
        get_agent_by_name=AsyncMock(
            return_value=SimpleNamespace(
                _db_agent_id="judge-agent", config=SimpleNamespace(llm_config={"model": judge_model})
            )
        ),
    )
    monkeypatch.setattr(evals_endpoint, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr(evals_endpoint, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(evals_endpoint, "_chat_with_agent_impl", provider_chat)
    app = FastAPI()
    app.include_router(evals_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[evals_endpoint.get_current_principal] = lambda: principal

    try:
        question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=owner_user_id,
            question_set=EvaluationQuestionSetInput(
                name="Draft email",
                questions=[
                    EvaluationQuestionInput(
                        question="Draft an email to john.carter@example.com about the Q2 review meeting next week.",
                        expected_answer="A draft email to John Carter about the Q2 review meeting next week.",
                    )
                ],
                eval_environment="core",
            ),
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post(
                "/api/v1/evals/runs",
                headers={"Idempotency-Key": f"judge-input-{uuid4().hex}"},
                json={
                    "question_set_ids": [question_set_id],
                    "agent_id": "agent-a",
                    "candidates": [{"model_id": judge_model, "reasoning": {"mode": "omitted"}}],
                },
            )
            assert created.status_code == 202, created.text
            run_id = created.json()["id"]
            run = await EvaluationRunService.get_run(run_id=run_id)
            assert run is not None and run.active_job_id
            ownership = await mark_processing(run.active_job_id)
            assert ownership is not None
            await evals_endpoint._execute_evaluation_run(
                run_id=run_id,
                current_user=principal,
                pending_items=await job_store.get_pending_items(run.active_job_id, limit=10),
                ownership=ownership,
            )
            assert await mark_completed(ownership)

        [message] = judge_messages
        lines = message.split("\n")
        sections = {
            heading: json.loads(lines[lines.index(f"## {heading}") + 1])
            for heading in ("Context", JUDGE_SECTION_HEADINGS[-1])
        }
        [artifact_id] = artifact_ids
        persisted = await ArtifactService.get_artifact(artifact_id)
        assert persisted is not None
        assert sections[JUDGE_SECTION_HEADINGS[-1]]["events"] == [
            {"kind": "artifact", "id": persisted.id, "type": persisted.artifact_type, "content": persisted.content}
        ]
        assert (sections["Context"]["eval_user"], sections["Context"]["eval_reference_datetime"]) == (
            {"name": eval_actor_name(), "email": eval_actor_email()},
            CORE_EVAL_REFERENCE_DATETIME.isoformat(),
        )
    finally:
        async with database.async_session_factory() as session, session.begin():
            await session.execute(
                text("DELETE FROM batch_jobs WHERE created_by_user_id = :owner"), {"owner": owner_user_id}
            )
            await session.execute(
                text("DELETE FROM evaluation_runs WHERE owner_user_id = :owner"), {"owner": owner_user_id}
            )
            if conversation_ids:
                await session.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
            if question_set_id is not None:
                await session.execute(
                    text("DELETE FROM evaluation_question_sets WHERE id = :question_set_id"),
                    {"question_set_id": question_set_id},
                )
        await close_database()
        set_current_tenant(None)
