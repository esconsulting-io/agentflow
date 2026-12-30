"""Real PostgreSQL coverage for reusable evaluation question sets."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints.eval_question_set_routes import list_evaluation_question_sets
from agentflow_core.app.endpoints.evals import router
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.content_sources.registry import LoadedExtension, extension_registry
from agentflow_core.database.connection import _tenant_database_registry, get_database, tenant_context
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.evals.datasets import EvaluationQuestionInput, QuestionTurn
from agentflow_core.evals.environment_registry import eval_environment_registry
from agentflow_core.evals.environments import EvalEnvironmentError
from agentflow_core.evals.question_set_persistence import EvaluationQuestionSetInput
from agentflow_core.evals.question_sets import find_packaged_question_set
from agentflow_core.evals.run_models import EvaluationModelConfig
from agentflow_core.evaluation_runs.evaluation_run_service import (
    EvaluationQuestionSetConflictError,
    EvaluationQuestionSetNotFoundError,
    EvaluationRunService,
)
from agentflow_core.extensions import AgentFlowExtension, EvaluationQuestionSetContribution
from agentflow_core.llm.reasoning import ReasoningConfig
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.session_database import clone_migrated_tenant

_JUDGE = EvaluationModelConfig(model_id="openai/gpt-5.4-mini", reasoning=ReasoningConfig())

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


def _extension_with_question_set(content_root: Path) -> AgentFlowExtension:
    scenario_file = content_root / "eval_question_sets" / "checks.json"
    scenario_file.parent.mkdir(parents=True)
    scenario_file.write_text(
        json.dumps(
            [
                {
                    "id": "standalone-1",
                    "source_conversation_id": "source",
                    "turns": [{"user_message": "Which region?", "reference_response": "EMEA."}],
                },
                {
                    "id": "follow-up",
                    "source_conversation_id": "source",
                    "turns": [
                        {"user_message": "Remember 17.", "reference_response": "I will remember 17."},
                        {"user_message": "What number?", "reference_response": "17."},
                    ],
                },
                {
                    "id": "standalone-2",
                    "source_conversation_id": "source",
                    "turns": [{"user_message": "Which quarter?", "reference_response": "Q3."}],
                },
            ]
        ),
        encoding="utf-8",
    )
    return AgentFlowExtension(
        id="customer-evals",
        version="1.0.0",
        content_root=content_root.resolve(),
        evaluation_question_sets=(
            EvaluationQuestionSetContribution(
                id="checks",
                name="Customer checks",
                scenario_file=scenario_file.resolve(),
                eval_environment="generic",
            ),
        ),
    )


async def _listed_question_sets(tenant: str, user_id: str) -> list[tuple[str, str, int]]:
    async with tenant_context(tenant):
        response = await list_evaluation_question_sets(
            limit=50,
            offset=0,
            cursor=None,
            current_user=authenticated_principal_fixture(user_id=user_id, tenant_name=tenant),
        )
    return [(item.id, item.source, item.excluded_scenario_count) for item in response.question_sets]


async def test_inactive_saved_environments_refuse_preflight_and_queue_without_changing_history(processing_tenant):
    """The real aggregate query and queue transaction must fail closed on an unloaded case environment."""
    database = await get_database()
    owner = canonical_test_user_id(f"inactive-eval-{uuid4().hex}")
    principal = authenticated_principal_fixture(user_id=owner, tenant_name=processing_tenant)
    assert eval_environment_registry.get("inactive_test") is None
    created_sets = []
    try:
        for default, override in [("inactive_test", None), (None, "inactive_test")]:
            question = EvaluationQuestionInput(
                turns=[QuestionTurn(question="Read the state", expected_answer="Unchanged")], eval_environment=override
            )
            set_id = await EvaluationRunService.create_question_set(
                owner_user_id=owner,
                question_set=EvaluationQuestionSetInput(
                    name="Preserved inactive set", eval_environment=default, questions=[question]
                ),
            )
            created_sets.append(set_id)
            with pytest.raises(EvalEnvironmentError, match="^Unknown eval environment 'inactive_test'$"):
                await EvaluationRunService.count_questions(question_set_ids=[set_id])
            with pytest.raises(EvalEnvironmentError, match="^Unknown eval environment 'inactive_test'$"):
                await EvaluationRunService.create_run(
                    question_set_ids=[set_id],
                    agent_id="agent-a",
                    candidates=[_JUDGE],
                    judge_agent_id="judge-a",
                    judge=_JUDGE,
                    execution_principal=principal,
                    idempotency_key=uuid4().hex,
                )
            saved = await EvaluationRunService.get_question_set(question_set_id=set_id)
            assert saved is not None
            assert saved.eval_environment == default
            assert saved.questions[0].eval_environment == override
            assert saved.questions[0].turns == [turn.model_dump(exclude_defaults=True) for turn in question.turns]
        async with database.async_session_factory() as session:
            assert await session.scalar(text("SELECT count(*) FROM evaluation_runs")) == 0
            assert await session.scalar(text("SELECT count(*) FROM batch_jobs")) == 0
    finally:
        for set_id in created_sets:
            await EvaluationRunService.delete_question_set(question_set_id=set_id)


async def test_question_sets_are_tenant_shared_and_run_questions_are_snapshotted(
    processing_tenant: str,
    tmp_path: Path,
) -> None:
    """Catches tenant sets hidden from teammates or leaking across tenants, reordered run questions, and edits
    rewriting run history."""
    database = await get_database()
    owner_user_id = canonical_test_user_id(f"eval-question-set-{uuid4().hex}")
    other_user_id = canonical_test_user_id(f"eval-question-set-other-{uuid4().hex}")
    principal = authenticated_principal_fixture(
        user_id=owner_user_id,
        tenant_name=processing_tenant,
    )
    question_set_ids: list[str] = []
    run_id: str | None = None
    job_id: str | None = None
    core_packaged_id = "packaged:agentflow:demo:demo_smoke"
    builtins = [(core_packaged_id, "packaged", 1), ("packaged:agentflow:generic:improver_review", "packaged", 0)]
    extension_packaged_id = "packaged:extension:customer-evals:checks"
    extension_snapshot = extension_registry.snapshot()
    environment_snapshot = eval_environment_registry.snapshot()

    try:
        assert await _listed_question_sets(processing_tenant, owner_user_id) == builtins
        extension_registry.register(
            LoadedExtension(
                module_name="customer_evals",
                descriptor=_extension_with_question_set(tmp_path / "content"),
            )
        )
        packaged = find_packaged_question_set(extension_packaged_id)
        assert packaged is not None
        questions = [
            EvaluationQuestionInput(
                turns=[QuestionTurn(question=f"Question {index}", expected_answer=f"Expected answer {index}.")],
                tool_mocks=[
                    {"tool_id": "read-tool", "tool_name": "read", "contract_hash": "a" * 64, "response": {"value": 7}}
                ]
                if index == 0
                else [],
            )
            for index in range(11)
        ]
        question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=owner_user_id,
            question_set=EvaluationQuestionSetInput(
                name="Launch review",
                eval_environment="demo",
                questions=questions,
            ),
        )
        question_set_ids.append(question_set_id)
        second_question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=owner_user_id,
            question_set=EvaluationQuestionSetInput(
                name="Safety review",
                eval_environment="generic",
                questions=[EvaluationQuestionInput(turns=[QuestionTurn(question="Safe?", expected_answer="Yes.")])],
            ),
        )
        question_set_ids.append(second_question_set_id)
        other_question_set_id = await EvaluationRunService.create_question_set(
            owner_user_id=other_user_id,
            question_set=EvaluationQuestionSetInput(
                name="Other user's set",
                questions=[EvaluationQuestionInput(turns=[QuestionTurn(question="Shared?", expected_answer="Yes.")])],
            ),
        )
        question_set_ids.append(other_question_set_id)

        question_set = await EvaluationRunService.get_question_set(
            question_set_id=question_set_id,
        )
        assert question_set is not None
        assert [item.turns for item in question_set.questions] == [
            [turn.model_dump(exclude_defaults=True) for turn in item.turns] for item in questions
        ]
        assert await _listed_question_sets(processing_tenant, owner_user_id) == [
            *builtins,
            (extension_packaged_id, "packaged", 0),
            (other_question_set_id, "user", 0),
            (second_question_set_id, "user", 0),
            (question_set_id, "user", 0),
        ]

        other_tenant = f"eval-isolation-{uuid4().hex[:12]}"
        provisioner = TenantProvisioner()
        await clone_migrated_tenant(other_tenant)
        try:
            assert await _listed_question_sets(other_tenant, owner_user_id) == [
                *builtins,
                (extension_packaged_id, "packaged", 0),
            ]
        finally:
            other_tenant_database = _tenant_database_registry.detach_for_testing(other_tenant)
            if other_tenant_database is not None:
                await other_tenant_database.close()
            result = await provisioner.deprovision_tenant(
                other_tenant,
                force=True,
                deprovision_s3_bucket=False,
            )
            if not result.database_dropped:
                raise RuntimeError(f"Disposable evaluation tenant was not dropped: {other_tenant}")

        run_id = await EvaluationRunService.create_run(
            question_set_ids=[second_question_set_id, packaged.id, other_question_set_id, question_set_id],
            agent_id="agent-a",
            candidates=[
                EvaluationModelConfig(model_id="openai/gpt-5.4-mini", reasoning=ReasoningConfig()),
                EvaluationModelConfig(model_id="openai/gpt-5.4", reasoning=ReasoningConfig()),
            ],
            judge_agent_id="judge-agent",
            judge=_JUDGE,
            execution_principal=principal,
            idempotency_key=f"question-set-snapshot-{uuid4().hex}",
        )
        queued_run = await EvaluationRunService.get_run(run_id=run_id)
        assert queued_run is not None
        job_id = queued_run.active_job_id

        replaced = await EvaluationRunService.replace_question_set(
            question_set_id=question_set_id,
            question_set=EvaluationQuestionSetInput(
                name="Launch review v2",
                questions=[
                    EvaluationQuestionInput(
                        turns=[
                            QuestionTurn(
                                question="What is next?", expected_answer="Review the candidate conversations first."
                            )
                        ]
                    )
                ],
            ),
        )
        assert replaced is not None
        assert replaced.id == question_set_id

        updated_set = await EvaluationRunService.get_question_set(
            question_set_id=question_set_id,
        )
        assert updated_set is not None
        assert updated_set.name == "Launch review v2"
        assert [item.turns for item in updated_set.questions] == [
            [{"question": "What is next?", "expected_answer": "Review the candidate conversations first."}]
        ]

        run = await EvaluationRunService.get_run(run_id=run_id)
        assert run is not None
        assert run.question_set_ids == [second_question_set_id, packaged.id, other_question_set_id, question_set_id]
        assert [(item.turns, item.eval_environment) for item in run.questions] == [
            ([{"question": "Safe?", "expected_answer": "Yes."}], "generic"),
            ([{"question": "Which region?", "expected_answer": "EMEA."}], "generic"),
            (
                [
                    {"question": "Remember 17.", "expected_answer": "I will remember 17."},
                    {"question": "What number?", "expected_answer": "17."},
                ],
                "generic",
            ),
            ([{"question": "Which quarter?", "expected_answer": "Q3."}], "generic"),
            ([{"question": "Shared?", "expected_answer": "Yes."}], None),
            *(([turn.model_dump(exclude_defaults=True) for turn in item.turns], "demo") for item in questions),
        ]
        assert [item.tool_mocks for item in run.questions] == [
            [],
            [],
            [],
            [],
            [],
            *[[mock.model_dump(mode="json") for mock in item.tool_mocks] for item in questions],
        ]
        assert [[attempt.model_id for attempt in question.candidate_attempts] for question in run.questions] == [
            ["openai/gpt-5.4-mini", "openai/gpt-5.4"]
        ] * len(run.questions)

        assert (
            await EvaluationRunService.delete_question_set(
                question_set_id=question_set_id,
            )
            is True
        )
        assert (
            await EvaluationRunService.get_question_set(
                question_set_id=question_set_id,
            )
            is None
        )
        remaining_run = await EvaluationRunService.get_run(run_id=run_id)
        assert remaining_run is not None
        assert remaining_run.question_set_ids == [
            second_question_set_id,
            packaged.id,
            other_question_set_id,
            question_set_id,
        ]
        with pytest.raises(EvaluationQuestionSetNotFoundError):
            await EvaluationRunService.create_run(
                question_set_ids=[question_set_id],
                agent_id="agent-a",
                candidates=[EvaluationModelConfig(model_id="openai/gpt-5.4-mini", reasoning=ReasoningConfig())],
                judge_agent_id="judge-agent",
                judge=_JUDGE,
                execution_principal=principal,
                idempotency_key=f"missing-question-set-{uuid4().hex}",
            )
    finally:
        extension_registry.restore(extension_snapshot)
        eval_environment_registry.restore(environment_snapshot)
        async with database.async_session_factory() as session, session.begin():
            if job_id is not None:
                await session.execute(text("DELETE FROM batch_jobs WHERE id = :job_id"), {"job_id": job_id})
            if run_id is not None:
                await session.execute(text("DELETE FROM evaluation_runs WHERE id = :run_id"), {"run_id": run_id})
            for question_set_id in question_set_ids:
                await session.execute(
                    text("DELETE FROM evaluation_question_sets WHERE id = :question_set_id"),
                    {"question_set_id": question_set_id},
                )


async def test_reserved_questions_are_saved_once_and_never_enter_the_development_run(processing_tenant):
    owner = canonical_test_user_id(f"eval-split-{uuid4().hex}")
    principal = authenticated_principal_fixture(user_id=owner, tenant_name=processing_tenant)
    dataset = EvaluationQuestionSetInput(
        name="Support",
        questions=[
            EvaluationQuestionInput(turns=[QuestionTurn(question="Hours?", expected_answer="Nine to five")]),
            EvaluationQuestionInput(
                turns=[QuestionTurn(question="Weekends?", expected_answer="Closed", review_split="holdout")]
            ),
        ],
    )
    key = uuid4().hex
    service = EvaluationRunService
    parent = await service.create_question_set(owner_user_id=owner, question_set=dataset, idempotency_key=key)
    assert await service.create_question_set(owner_user_id=owner, question_set=dataset, idempotency_key=key) == parent
    saved = await service.get_question_set(question_set_id=parent)
    assert saved.holdout_set_id and saved.holdout_set_id != parent
    assert await service.count_questions(question_set_ids=[parent]) == 1

    for set_id, question, reserved in [(parent, "Hours?", False), (saved.holdout_set_id, "Weekends?", True)]:
        run_id = await service.create_run(
            question_set_ids=[set_id],
            agent_id="agent-a",
            candidates=[_JUDGE],
            judge_agent_id="judge-a",
            judge=_JUDGE,
            execution_principal=principal,
            idempotency_key=uuid4().hex,
        )
        run = await service.get_run(run_id=run_id)
        assert [item.turns[0]["question"] for item in run.questions] == [question]
        run.status = "completed"
        _, _, is_holdout, linked = await service.get_run_details(run)
        assert is_holdout is reserved
        assert linked == ([] if reserved else [saved.holdout_set_id])

    with pytest.raises(EvaluationQuestionSetConflictError, match="Keep reserved questions separate"):
        await service.replace_question_set(question_set_id=saved.holdout_set_id, question_set=dataset)
    await service.delete_question_set(question_set_id=saved.holdout_set_id)
    assert (await service.get_question_set(question_set_id=parent)).holdout_set_id is None


async def test_question_set_create_key_serializes_devices_and_survives_deletion(
    processing_tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two requests with one key create one set, while changed input and deleted sets cannot reuse the key."""
    owner = canonical_test_user_id(f"question-set-owner-{uuid4().hex}")
    teammate = canonical_test_user_id(f"question-set-teammate-{uuid4().hex}")
    barrier = asyncio.Barrier(2)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(router, prefix="/api/v1")

    async def user(request: Request):
        if request.headers.get("X-Test-Overlap"):
            await barrier.wait()
        user_id = teammate if request.headers.get("X-Test-Teammate") else owner
        return authenticated_principal_fixture(user_id=user_id, tenant_name=processing_tenant)

    app.dependency_overrides[get_current_principal] = user
    path = "/api/v1/evals/question-sets"
    headers = {"Idempotency-Key": uuid4().hex}
    overlapping_headers = {**headers, "X-Test-Overlap": "yes"}
    body = {
        "name": "Handover",
        "eval_environment": None,
        "questions": [{"turns": [{"question": "Where is the checklist?", "expected_answer": "Wiki"}]}],
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first, second = await asyncio.wait_for(
            asyncio.gather(
                client.post(path, json=body, headers=overlapping_headers),
                client.post(path, json={**body, "eval_environment": None}, headers=overlapping_headers),
            ),
            timeout=15,
        )
        assert first.status_code == second.status_code == 201
        assert first.json() == second.json()
        set_id = first.json()["id"]
        assert first.json()["name"] == body["name"]
        assert len(first.json()["question_item_ids"]) == 1
        database = await get_database()
        async with database.async_session_factory() as session:
            assert (
                await session.scalar(
                    text("SELECT count(*) FROM evaluation_question_sets WHERE owner_user_id = :owner"), {"owner": owner}
                )
                == 1
            )

        conflict = await client.post(path, json={**body, "name": "A different draft"}, headers=headers)
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "question_set_idempotency_conflict"
        assert conflict.json()["details"] == {"question_set_id": set_id}
        saved = await client.get(f"{path}/{set_id}")
        assert saved.status_code == 200
        assert saved.json()["name"] == body["name"]

        environmental_body = {**body, "eval_environment": "generic"}
        environmental_key = {"Idempotency-Key": uuid4().hex}
        environmental_set = await client.post(path, json=environmental_body, headers=environmental_key)
        assert environmental_set.status_code == 201
        get_environment = eval_environment_registry.get
        with monkeypatch.context() as scoped:
            scoped.setattr(
                eval_environment_registry, "get", lambda name: None if name == "generic" else get_environment(name)
            )
            recovered = await client.post(path, json=environmental_body, headers=environmental_key)
            assert recovered.status_code == 201
            assert recovered.json()["id"] == environmental_set.json()["id"]
            rejected = await client.post(path, json=environmental_body, headers={"Idempotency-Key": uuid4().hex})
            assert rejected.status_code == 422
            assert rejected.json()["code"] == "invalid_eval_environment"
        await client.delete(f"{path}/{environmental_set.json()['id']}")

        unrelated = await client.post(path, json=body, headers={**headers, "X-Test-Teammate": "yes"})
        assert unrelated.status_code == 201
        assert unrelated.json()["owner_user_id"] == teammate
        assert unrelated.json()["id"] != set_id

        deleted = await client.delete(f"{path}/{set_id}")
        assert deleted.status_code == 204
        replay = await client.post(path, json=body, headers=headers)
        assert replay.status_code == 410
        assert replay.json()["code"] == "question_set_create_deleted"
        async with database.async_session_factory() as session:
            assert (
                await session.scalar(
                    text("SELECT count(*) FROM evaluation_question_sets WHERE owner_user_id = :owner"), {"owner": owner}
                )
                == 0
            )
