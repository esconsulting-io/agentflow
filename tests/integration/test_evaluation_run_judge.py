"""PostgreSQL coverage for the judge model and reasoning a run is created with."""

from __future__ import annotations

import json
import os
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select, text

from agentflow_core.agent_catalog import shared_registry
from agentflow_core.app.endpoints import evals as evals_endpoint
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.batch.job_store import get_status
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.connection import get_database, set_current_tenant
from agentflow_core.database.migration_models import Conversation
from agentflow_core.evals.judge_contract import JUDGE_SERIALIZATION_VERSION, EvaluationJudgeContract
from agentflow_core.evals.judge_input import JUDGE_INSTRUCTIONS
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.job_control.job_metadata import parse_metadata_dict
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.plugins.budget_context import BudgetSubject
from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules
from agentflow_core.utils.service_registry import ServiceRegistry
from agentflow_core.workers.batch_worker import _request_payload_from_job
from scripts.eval.benchmark import audit_run
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.prepared_catalog("OPENAI_API_KEY")]


class _JudgeWireLLM(MockLLMService):
    """The provider boundary: records the model and reasoning every judge call is sent with."""

    def __init__(self) -> None:
        super().__init__()
        self.judge_calls: list[tuple[str, ReasoningConfig | None]] = []

    async def create_chat_completion(self, *args, **kwargs):
        if kwargs.get("response_format") is not None:
            self.judge_calls.append((kwargs["model"], kwargs.get("reasoning")))
        return await super().create_chat_completion(*args, **kwargs)

    def _get_intelligent_response(self, messages, tools):
        user_text = "\n".join(str(message.get("content")) for message in messages if message.get("role") == "user")
        if JUDGE_INSTRUCTIONS.splitlines()[0] in user_text:
            return json.dumps(
                {
                    "verdict": "pass",
                    "reason": "The answer is 42.",
                    "turns": [{"turn": 1, "verdict": "pass", "reason": "The answer is 42."}],
                }
            ), None
        return "42", None


async def test_run_judge_dispatches_every_judge_attempt_and_rerun_and_is_reported(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """Fails when a run's requested judge model or reasoning is not what every judge call sends (first attempts,
    judge reruns and candidate reruns alike), when an omitted judge does not send the judge agent's configured model
    and reasoning, or when the run, runs list, report or preflight do not expose the judge the run uses."""
    register_runtime_catalog_modules()
    registry = DatabaseBackedRegistry(cache_enabled=False)
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", registry)
    await registry.ensure_tenant_ready()
    db = await get_database()
    judge_agent = await AgentDefinitionStore(db).get_agent_by_name("EvaluationJudgeAgent")
    assert judge_agent is not None
    original_judge_config = dict(judge_agent.llm_config)
    await AgentCatalogStore(db).update_agent(
        judge_agent.id,
        {"llm_config": {"model": "openai/gpt-5.4-mini", "reasoning": {"mode": "effort", "effort": "low"}}},
    )
    agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    assert agent is not None
    llm = _JudgeWireLLM()
    ServiceRegistry.register("llm_service", llm)

    tenant = os.environ["TENANT"]
    user_id = canonical_test_user_id(f"eval-judge-{uuid4().hex}")
    principal = authenticated_principal_fixture(
        user_id=user_id,
        tenant_name=tenant,
        runtime_budget_context=tenant_budget_context(tenant).model_copy(
            update={"actor_subject": BudgetSubject(provider="default", subject_type="user", subject_id=user_id)}
        ),
    )

    async def current_principal():
        set_current_tenant(tenant)
        return principal

    app = FastAPI()
    app.include_router(evals_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[get_current_principal] = current_principal
    requested = {
        "model_id": "openai/gpt-5.4",
        "reasoning": {"mode": "effort", "effort": "high", "reasoning_budget_tokens": None},
    }
    # EvaluationJudgeAgent's llm_config.
    configured = {
        "model_id": "openai/gpt-5.4-mini",
        "reasoning": {"mode": "effort", "effort": "low", "reasoning_budget_tokens": None},
    }

    async def process_active_job(client: AsyncClient, run_id: str) -> dict:
        run = await EvaluationRunService.get_run(run_id=run_id)
        assert run is not None
        job = await get_status(run.active_job_id)
        assert job is not None
        metadata = parse_metadata_dict(job["metadata"])
        assert metadata is not None
        await evals_endpoint.process_evaluation_run_job(
            job_id=job["id"],
            request_payload=_request_payload_from_job(job, metadata),
            budget_context=metadata["budget_context"],
            tenant_id=tenant,
            user_id=job["created_by_user_id"],
        )
        response = await client.get(f"/api/v1/evals/runs/{run_id}")
        assert response.status_code == 200, response.text
        return response.json()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            question_set = await client.post(
                "/api/v1/evals/question-sets",
                json={
                    "name": f"Judge {uuid4().hex}",
                    "questions": [{"turns": [{"question": "6 x 7?", "expected_answer": "42"}]}],
                },
            )
            assert question_set.status_code == 201, question_set.text
            body = {
                "question_set_ids": [question_set.json()["id"]],
                "agent_id": agent.id,
                "candidates": [{"model_id": "openai/gpt-5.4-mini", "reasoning": {"mode": "omitted"}}],
            }

            preflights = []
            for extra in ({"judge": requested}, {}):
                response = await client.post("/api/v1/evals/runs/preflight", json=body | extra)
                assert response.status_code == 200, response.text
                preflights.append(response.json()["judge"])
            assert preflights == [requested, configured]

            created = await client.post(
                "/api/v1/evals/runs", headers={"Idempotency-Key": uuid4().hex}, json=body | {"judge": requested}
            )
            assert created.status_code == 202, created.text
            run_id = created.json()["id"]
            finished = await process_active_job(client, run_id)
            (attempt,) = finished["questions"][0]["candidate_attempts"]
            (judge,) = attempt["judge_attempts"]
            assert (attempt["status"], judge["status"], judge["verdict"]["verdict"]) == (
                "completed",
                "completed",
                "pass",
            )

            assert judge["human_review_available"] is True
            # A public API snapshot must feed the same offline scorer as the queue, without another judge.
            from agentflow_core.evals.regression import ProductRunReceipt, product_scoring_receipt
            from scripts.eval import product

            published = await client.get(f"/api/v1/evals/runs/{run_id}")
            assert published.status_code == 200, published.text
            snapshot = tmp_path / "product-run.json"
            snapshot.write_text(json.dumps({"schema_version": 1, "run": published.json()}))
            score_args = product.parse_args(["score", "--receipt", str(snapshot)])
            before_scoring = len(llm.judge_calls)
            score, score_code = product.run(score_args)
            assert score_code == 0
            assert score == product_scoring_receipt(
                ProductRunReceipt.model_validate(published.json()), candidate_position=0
            ).model_dump(mode="json")
            assert score["questions"][0]["judge_attempt_id"] == judge["id"]
            assert score["questions"][0]["verdict"] == "pass"
            assert len(llm.judge_calls) == before_scoring
            reviews_url = f"/api/v1/evals/runs/{run_id}/judge-reviews"
            review_url = f"/api/v1/evals/runs/{run_id}/judge-attempts/{judge['id']}/review"
            assert (await client.get(reviews_url)).json() == {"labels": []}
            calibration_url = f"/api/v1/evals/runs/{run_id}/judge-calibration"
            assert (await client.get(calibration_url)).json() == {"can_reserve": False, "label_count": 0, "groups": []}
            first_review = {"verdict": "fail", "expected_revision": 0}
            reviewed = await client.put(review_url, json=first_review)
            assert reviewed.status_code == 200, reviewed.text
            assert reviewed.json()["annotator_id"] == user_id and reviewed.json()["revision"] == 1
            assert (await client.put(review_url, json=first_review)).json() == reviewed.json()
            assert (await client.put(review_url, json={"verdict": "pass", "expected_revision": 0})).status_code == 409
            group = (await client.get(calibration_url)).json()["groups"][0]
            assert group["agreement"] == 0 and group["confusion_matrix"]["judge_pass_human_fail"] == 1
            corrected = await client.put(review_url, json={"verdict": "pass", "expected_revision": 1})
            assert corrected.status_code == 200 and corrected.json()["revision"] == 2
            assert (await client.put(review_url.replace(run_id, "absent-run"), json=first_review)).status_code == 404

            judge_rerun = await client.post(
                f"/api/v1/evals/runs/{run_id}/judge-attempts/{judge['id']}/rerun",
                headers={"Idempotency-Key": uuid4().hex},
            )
            assert judge_rerun.status_code == 202, judge_rerun.text
            assert (await client.get(calibration_url)).json()["can_reserve"] is False
            await process_active_job(client, run_id)
            candidate_rerun = await client.post(
                f"/api/v1/evals/runs/{run_id}/candidate-attempts/{attempt['id']}/rerun",
                headers={"Idempotency-Key": uuid4().hex},
            )
            assert candidate_rerun.status_code == 202, candidate_rerun.text
            rerun = await process_active_job(client, run_id)

            # Only the original candidate and its exact rejudge are paired. A second candidate
            # execution must not inflate judge agreement.
            async with db.async_session_factory() as session:
                report = await audit_run(session, run_id, {}, replay=2)
            assert (report["paired"], report["changed"], report["unverified"]) == (1, 0, [])
            [case] = report["cases"]
            assert case["candidate_attempt_id"] == attempt["id"]
            assert [item["human_verdict"] for item in case["judgments"]] == ["pass", None]
            assert [item["id"] for item in case["judgments"]] == [
                item["id"] for item in rerun["questions"][0]["candidate_attempts"][0]["judge_attempts"]
            ]

            from agentflow_core.evals.calibration import HumanJudgeLabels, calibrate_product_judges

            label_response = await client.get(reviews_url)
            assert label_response.json() == {"labels": [corrected.json()]}
            calibration = calibrate_product_judges(
                [ProductRunReceipt.model_validate(rerun)], HumanJudgeLabels.model_validate(label_response.json())
            )
            online = await client.get(calibration_url)
            assert online.status_code == 200, online.text
            expected = {k: v for k, v in calibration["groups"][0].items() if k != "labels"}
            assert online.json() == {"can_reserve": True, "label_count": 1, "groups": [expected]}
            set_url = f"/api/v1/evals/runs/{run_id}/review-set"
            batch = {"split": "development", "ai_labels": {judge["id"]: "fail"}}
            invalid = {**batch, "ai_labels": {judge["id"]: "fail", "unrelated": "pass"}}
            assert (await client.post(set_url, json=invalid)).status_code == 409
            saved = await client.post(set_url, json=batch)
            assert saved.is_success, saved.text
            turn = saved.json()["questions"][0]["turns"][0]
            assert (turn["reviewer_type"], turn["expected_answer"]) == ("ai", "fail")
            assert (await client.get(calibration_url)).json()["groups"] == [expected]
            assert (await client.post(set_url, json={**batch, "split": "holdout"})).status_code == 409

            assert expected["count"] == 1 and expected["agreement"] == 1 and expected["cohen_kappa"] is None
            assert (await client.get(calibration_url.replace(run_id, "absent-run"))).status_code == 404
            default_run = await client.post("/api/v1/evals/runs", headers={"Idempotency-Key": uuid4().hex}, json=body)
            assert default_run.status_code == 202, default_run.text
            default_run_id = default_run.json()["id"]
            await process_active_job(client, default_run_id)

            high = ReasoningConfig(mode="effort", effort="high")
            assert llm.judge_calls == [
                ("openai/gpt-5.4", high),
                ("openai/gpt-5.4", high),
                ("openai/gpt-5.4", high),
                ("openai/gpt-5.4-mini", ReasoningConfig(mode="effort", effort="low")),
            ]
            judges = [
                judge for attempt in rerun["questions"][0]["candidate_attempts"] for judge in attempt["judge_attempts"]
            ]
            assert [(judge["model_id"], judge["status"]) for judge in judges] == [("openai/gpt-5.4", "completed")] * 3
            contracts = [EvaluationJudgeContract.model_validate(judge["judge_contract"]) for judge in judges]
            assert {contract.instructions for contract in contracts} == {JUDGE_INSTRUCTIONS}
            assert {contract.serialization_version for contract in contracts} == {JUDGE_SERIALIZATION_VERSION}
            assert len({contract.sha256 for contract in contracts}) == 1
            # These are persisted receipts, not a synthesized current version on read.
            async with db.async_session_factory() as session:
                retained = (
                    (
                        await session.execute(
                            text(
                                "SELECT judge_contract, verdict->>'method' AS scoring_method "
                                "FROM evaluation_judge_attempts WHERE id = ANY(:ids)"
                            ),
                            {"ids": [judge["id"] for judge in judges]},
                        )
                    )
                    .mappings()
                    .all()
                )
            assert {value["judge_contract"]["sha256"] for value in retained} == {contracts[0].sha256}
            assert {value["scoring_method"] for value in retained} == {"model"}
            async with db.async_session_factory() as session:
                titles = set(
                    await session.scalars(
                        select(Conversation.title).where(
                            Conversation.id.in_([judge["conversation_id"] for judge in judges])
                        )
                    )
                )
            assert titles == {"Judge · openai/gpt-5.4 · high"}
            async with db.async_session_factory() as session:
                await session.execute(
                    text("UPDATE evaluation_judge_attempts SET judge_contract=NULL WHERE id=:id"),
                    {"id": judges[0]["id"]},
                )
                await session.commit()
            historical = (await client.get(f"/api/v1/evals/runs/{run_id}")).json()
            old = next(
                item
                for question in historical["questions"]
                for attempt in question["candidate_attempts"]
                for item in attempt["judge_attempts"]
                if item["id"] == judges[0]["id"]
            )
            assert old["judge_contract"] is None and old["human_review_available"] is False
            historical_review = await client.put(
                f"/api/v1/evals/runs/{run_id}/judge-attempts/{old['id']}/review",
                json={"verdict": "pass", "expected_revision": 0},
            )
            assert historical_review.status_code == 409

            listed = {run["id"]: run["judge"] for run in (await client.get("/api/v1/evals/runs")).json()["runs"]}
            reports = [
                (await client.get(f"/api/v1/evals/runs/{rid}/report")).json()["judge"]
                for rid in (run_id, default_run_id)
            ]
            assert (rerun["judge"], listed[run_id], listed[default_run_id], reports) == (
                requested,
                requested,
                configured,
                [requested, configured],
            )
    finally:
        async with db.async_session_factory() as session, session.begin():
            owner = {"owner": user_id}
            await session.execute(
                text(
                    """
                    DELETE FROM conversations WHERE id IN (
                        SELECT candidate.conversation_id FROM evaluation_candidate_attempts AS candidate
                        JOIN evaluation_questions AS question ON question.id = candidate.question_id
                        JOIN evaluation_runs AS run ON run.id = question.run_id
                        WHERE run.owner_user_id = :owner
                        UNION
                        SELECT judge.conversation_id FROM evaluation_judge_attempts AS judge
                        JOIN evaluation_candidate_attempts AS candidate ON candidate.id = judge.candidate_attempt_id
                        JOIN evaluation_questions AS question ON question.id = candidate.question_id
                        JOIN evaluation_runs AS run ON run.id = question.run_id
                        WHERE run.owner_user_id = :owner
                    )
                    """
                ),
                owner,
            )
            await session.execute(text("DELETE FROM batch_jobs WHERE created_by_user_id = :owner"), owner)
            await session.execute(text("DELETE FROM evaluation_runs WHERE owner_user_id = :owner"), owner)
            await session.execute(text("DELETE FROM evaluation_question_sets WHERE owner_user_id = :owner"), owner)
        await AgentCatalogStore(db).update_agent(judge_agent.id, {"llm_config": original_judge_config})
