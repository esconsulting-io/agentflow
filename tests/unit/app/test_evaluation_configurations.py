"""Direct adoption must use a fully judged, unchanged configuration and canonical creation permissions."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.api_errors import ApiError, api_error_handler
from app.endpoints import evaluation_configurations as direct
from app.middleware.auth0_middleware import get_current_principal
from tests.fixtures.principals import authenticated_principal_fixture


@pytest.fixture
def comparison(monkeypatch):
    principal = authenticated_principal_fixture(
        user_id="direct-eval-owner", tenant_name="test", token_scopes=["agentflow:admin"]
    )
    reasoning = {"mode": "effort", "effort": "low"}

    def selected():
        return SimpleNamespace(
            agent_id="source-agent",
            model_id="openai/gpt-5.4-nano",
            reasoning=deepcopy(reasoning),
            candidate_position=1,
            attempt_number=1,
            status="completed",
            label=None,
            request_overrides={"selected_tools": [], "skills": [], "artifacts": [], "temperature": 1},
            judge_attempts=[
                SimpleNamespace(
                    attempt_number=1,
                    status="completed",
                    model_id="openai/gpt-5.4-mini",
                    reasoning=deepcopy(reasoning),
                    verdict={"verdict": "pass"},
                    judge_agent_id="judge-agent",
                )
            ],
        )

    run = SimpleNamespace(
        id="source-run",
        status="completed",
        source_evaluation=None,
        agent_configuration=None,
        question_set_ids=["working-set"],
        judge_model_id="openai/gpt-5.4-mini",
        judge_reasoning=deepcopy(reasoning),
        questions=[SimpleNamespace(id=f"question-{n}", candidate_attempts=[selected()]) for n in range(2)],
    )
    # A sibling's execution failure must not hide the healthy selected configuration.
    run.questions[0].candidate_attempts.append(SimpleNamespace(candidate_position=0, attempt_number=1, status="failed"))
    snapshot = {
        "agent_id": "source-agent",
        "fingerprint": "a" * 64,
        "baseline_run_id": None,
        "definition": {"authored": "original"},
    }
    monkeypatch.setattr(direct.evals, "require_tenant_evaluation_run", AsyncMock(return_value=run))
    monkeypatch.setattr(direct.EvaluationRunService, "get_agent_configuration", AsyncMock(return_value=snapshot))
    guard = AsyncMock()
    monkeypatch.setattr(direct, "require_person_editable_configuration", guard)
    create_agent = AsyncMock(
        return_value=direct.lab.AgentLabPromotedAgent(
            agent_id="new-agent", name="Improved", description="Original description"
        )
    )
    monkeypatch.setattr(direct.lab, "create_improved_agent", create_agent)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(direct.router, prefix="/api/v1")
    app.dependency_overrides[get_current_principal] = lambda: principal
    return SimpleNamespace(
        client=TestClient(app), principal=principal, run=run, snapshot=snapshot, guard=guard, create_agent=create_agent
    )


def test_direct_adoption_binds_selected_model_resources_and_saved_source(comparison):
    before = deepcopy(comparison.snapshot)
    response = comparison.client.post("/api/v1/evals/runs/source-run/configurations/1/adopt", json={"name": "Improved"})
    assert response.status_code == 201
    assert response.json() == {
        "agent_id": "new-agent",
        "name": "Improved",
        "description": "Original description",
        "initial_configuration_fingerprint": None,
        "validation_run_id": None,
        "validation_candidate_position": None,
        "validation_question_count": None,
        "validation_trials_per_question": None,
        "source_change": None,
    }
    call = comparison.create_agent.call_args.kwargs
    assert call["source_agent_id"] == "source-agent"
    assert call["source_config_fingerprint"] == "a" * 64
    assert call["description"] is None
    assert call["tested_runtime"]["model"] == "openai/gpt-5.4-nano"
    assert call["tested_runtime"]["reasoning"] == {"mode": "effort", "effort": "low"}
    assert call["effective_config"].selected_tools == []
    assert call["creation_metadata"] == {"evaluation_origin": {"run_id": "source-run", "candidate_position": 1}}
    comparison.guard.assert_awaited_once_with("source-agent", comparison.principal.user_id, {"authored": "original"})
    assert call["recorded_definition"] == {"authored": "original"}
    assert comparison.snapshot == before


@pytest.mark.parametrize("failure", ["legacy", "drift", "failed", "unjudged", "inconsistent", "judge_changed", "lab"])
def test_direct_adoption_rejects_unverified_or_changed_evidence_without_creating(comparison, monkeypatch, failure):
    selected = comparison.run.questions[1].candidate_attempts[0]
    if failure == "legacy":
        monkeypatch.setattr(direct.EvaluationRunService, "get_agent_configuration", AsyncMock(return_value=None))
    elif failure == "drift":
        comparison.guard.side_effect = direct.EvaluationConfigurationConflict(
            "The agent or its assigned resources changed"
        )
    elif failure == "failed":
        selected.status = "failed"
    elif failure == "unjudged":
        selected.judge_attempts[0].status = "failed"
    elif failure == "inconsistent":
        selected.request_overrides = {"skills": ["different-skill"]}
    elif failure == "judge_changed":
        selected.judge_attempts[0].model_id = "openai/gpt-5.4"
    else:
        comparison.run.source_evaluation = {"session_id": "private-lab"}
    response = comparison.client.post("/api/v1/evals/runs/source-run/configurations/1/adopt", json={"name": "Improved"})
    assert response.status_code == 409
    comparison.create_agent.assert_not_awaited()


def test_direct_adoption_uses_canonical_admin_permission(comparison):
    non_admin = comparison.principal.model_copy(update={"token_scopes": []})
    comparison.client.app.dependency_overrides[get_current_principal] = lambda: non_admin
    response = comparison.client.post("/api/v1/evals/runs/source-run/configurations/1/adopt", json={"name": "Improved"})
    assert response.status_code == 403
    assert response.json()["code"] == "permission_denied"
    assert response.json()["message"] == "Tenant admin permission required to create an agent."
    assert response.json()["detail"] == response.json()["message"]
    comparison.create_agent.assert_not_awaited()


@pytest.mark.parametrize("payload", [{"name": " "}, {"name": "Improved", "model": "other-model"}])
def test_direct_adoption_rejects_client_configuration_injection(comparison, payload):
    response = comparison.client.post("/api/v1/evals/runs/source-run/configurations/1/adopt", json=payload)
    assert response.status_code == 422
    comparison.create_agent.assert_not_awaited()


def test_direct_validation_keeps_the_tested_configuration_and_judge_without_modifying_source(comparison, monkeypatch):
    before = deepcopy(comparison.snapshot)
    monkeypatch.setattr(direct, "get_execution_principal", AsyncMock(return_value=comparison.principal))
    runnable = AsyncMock()
    monkeypatch.setattr(direct.evals, "require_runnable_evaluation_models", runnable)
    create = AsyncMock(return_value="new-validation")
    monkeypatch.setattr(direct.EvaluationRunService, "create_run", create)
    monkeypatch.setattr(
        direct.EvaluationRunService, "get_run", AsyncMock(return_value=SimpleNamespace(id="new-validation"))
    )
    monkeypatch.setattr(
        direct.EvaluationRunService, "get_judge_request_overrides", AsyncMock(return_value={"max_tokens": 4096})
    )
    monkeypatch.setattr(direct.evals, "evaluation_run_response", AsyncMock(return_value={"id": "new-validation"}))
    # Exercise the real handler; response serialization is already owned by the common eval route tests.
    import asyncio

    result = asyncio.run(
        direct.validate_evaluation_configuration(
            request=direct.EvaluationConfigurationValidationRequest(
                question_set_ids=["separate-set"], max_cost_usd="0.25"
            ),
            http_request=SimpleNamespace(),
            run_id="source-run",
            candidate_position=1,
            idempotency_key="direct-check",
            current_user=comparison.principal,
        )
    )
    assert result == {"id": "new-validation"}
    call = create.call_args.kwargs
    comparison.guard.assert_not_awaited()
    assert call["record_agent_configuration"] is True
    assert call["candidates"][0].model_id == "openai/gpt-5.4-nano"
    assert (
        call["candidates"][0].request_overrides == comparison.run.questions[1].candidate_attempts[0].request_overrides
    )
    assert call["judge"].model_id == "openai/gpt-5.4-mini"
    assert call["judge"].request_overrides == {"max_tokens": 4096}
    assert call["agent_configuration"] == {
        **before,
        "baseline_run_id": "source-run",
        "source_run_id": "source-run",
        "source_candidate_position": 1,
        "purpose": "validation",
    }
    runnable.assert_awaited_once_with(
        comparison.principal.tenant_name,
        principal=comparison.principal,
        candidate_model_ids=["openai/gpt-5.4-nano"],
        judge_model_ids=["openai/gpt-5.4-mini"],
    )
    assert comparison.snapshot == before


@pytest.mark.parametrize(
    ("failure", "status"),
    [
        (direct.EvaluationQuestionSetNotFoundError("removed-set"), 404),
        (direct.EvaluationConfigurationConflict("The agent changed"), 409),
        (ValueError("Choose different questions"), 422),
    ],
)
def test_direct_validation_surfaces_actionable_failures_without_a_second_preflight(
    comparison, monkeypatch, failure, status
):
    import asyncio

    monkeypatch.setattr(direct, "get_execution_principal", AsyncMock(return_value=comparison.principal))
    monkeypatch.setattr(direct.evals, "require_runnable_evaluation_models", AsyncMock())
    monkeypatch.setattr(direct.EvaluationRunService, "get_judge_request_overrides", AsyncMock(return_value={}))
    monkeypatch.setattr(direct.EvaluationRunService, "create_run", AsyncMock(side_effect=failure))
    with pytest.raises(ApiError) as error:
        asyncio.run(
            direct.validate_evaluation_configuration(
                request=direct.EvaluationConfigurationValidationRequest(
                    question_set_ids=["separate-set"], max_cost_usd="0.25"
                ),
                http_request=SimpleNamespace(),
                run_id="source-run",
                candidate_position=1,
                idempotency_key="same-direct-check",
                current_user=comparison.principal,
            )
        )
    assert error.value.status_code == status
    assert str(failure) in str(error.value.detail)
    comparison.guard.assert_not_awaited()
