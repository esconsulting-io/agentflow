from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentflow_core.app.endpoints import scheduled_jobs
from agentflow_core.app.endpoints.principal_guards import MACHINE_SCHEDULED_JOBS_SCOPE
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.utils.principal_ref import PrincipalRef
from agentflow_core.workers.scheduled_job_service import UnknownScheduledJobTypeError
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(scheduled_jobs.router)
    return app


async def _machine_principal() -> AuthenticatedPrincipal:
    identity = PrincipalRef(
        provider="auth0",
        issuer="https://tenant.auth0.test",
        subject="contoso-api-client@clients",
        kind="service",
    )
    return authenticated_principal_fixture(
        identity=identity,
        credential_identity=identity,
        email="service-user",
        tenant_name="contoso",
        name="contoso-api",
        auth0_client_id="contoso-api-client",
        token_scopes=[MACHINE_SCHEDULED_JOBS_SCOPE],
    )


async def _unscoped_machine_principal() -> AuthenticatedPrincipal:
    identity = PrincipalRef(
        provider="auth0",
        issuer="https://tenant.auth0.test",
        subject="contoso-api-client@clients",
        kind="service",
    )
    return authenticated_principal_fixture(
        identity=identity,
        credential_identity=identity,
        email="service-user",
        tenant_name="contoso",
        name="contoso-api",
        auth0_client_id="contoso-api-client",
        token_scopes=[],
    )


async def _user_principal() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_123"),
        email="user@example.com",
        tenant_name="contoso",
        name="Example User",
        principal_type="user",
    )


def test_list_returns_jobs_and_executions(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[scheduled_jobs.get_current_principal] = _machine_principal
    client = TestClient(app)

    next_run = datetime(2026, 7, 25, 8, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        scheduled_jobs,
        "list_scheduled_jobs",
        AsyncMock(
            return_value=[
                {
                    "id": "job-1",
                    "job_type": "recommendation_generation",
                    "schedule": "0 8 * * *",
                    "timezone": "UTC",
                    "active": True,
                    "next_run_at": next_run,
                    "last_run_at": None,
                    "last_error": "persist failed api_key=fixture-last-error",
                    "last_duration_ms": 12,
                    "created_at": next_run,
                    "updated_at": next_run,
                    "executions": [
                        {
                            "id": "exec-1",
                            "execution_key": "job-1:2026-07-24T08:00:00+00:00",
                            "status": "failed",
                            "started_at": next_run,
                            "completed_at": next_run,
                            "error": "persist failed api_key=fixture-execution-error",
                        }
                    ],
                }
            ]
        ),
    )

    response = client.get("/internal/scheduled-jobs")

    assert response.status_code == 200
    body = response.json()
    assert body["jobs"][0]["job_type"] == "recommendation_generation"
    assert body["jobs"][0]["active"] is True
    assert "fixture-last-error" not in body["jobs"][0]["last_error"]
    assert body["jobs"][0]["executions"][0]["status"] == "failed"
    assert "fixture-execution-error" not in body["jobs"][0]["executions"][0]["error"]


def test_list_rejects_user_principal(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[scheduled_jobs.get_current_principal] = _user_principal
    client = TestClient(app)
    list_mock = AsyncMock()
    monkeypatch.setattr(scheduled_jobs, "list_scheduled_jobs", list_mock)

    response = client.get("/internal/scheduled-jobs")

    assert response.status_code == 403
    assert response.json() == {"detail": "Scheduled jobs endpoint requires a machine principal."}
    list_mock.assert_not_awaited()


def test_list_rejects_machine_without_scope(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[scheduled_jobs.get_current_principal] = _unscoped_machine_principal
    client = TestClient(app)
    list_mock = AsyncMock()
    monkeypatch.setattr(scheduled_jobs, "list_scheduled_jobs", list_mock)

    response = client.get("/internal/scheduled-jobs")

    assert response.status_code == 403
    assert response.json() == {"detail": f"Machine token is missing required scope: {MACHINE_SCHEDULED_JOBS_SCOPE}"}
    list_mock.assert_not_awaited()


def test_activate_upserts_catalog_default(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[scheduled_jobs.get_current_principal] = _machine_principal
    client = TestClient(app)

    next_run = datetime(2026, 7, 25, 8, 0, tzinfo=timezone.utc)
    activate_mock = AsyncMock(
        return_value={
            "id": "job-1",
            "job_type": "recommendation_generation",
            "schedule": "0 8 * * *",
            "timezone": "UTC",
            "active": True,
            "next_run_at": next_run,
            "last_run_at": None,
            "last_error": None,
            "last_duration_ms": None,
            "created_at": next_run,
            "updated_at": next_run,
        }
    )
    monkeypatch.setattr(scheduled_jobs, "activate_scheduled_job", activate_mock)

    response = client.post("/internal/scheduled-jobs/recommendation_generation/activate")

    assert response.status_code == 200
    assert response.json()["active"] is True
    assert response.json()["last_error"] is None
    activate_mock.assert_awaited_once_with("recommendation_generation")


def test_activate_rejects_unknown_job_type(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[scheduled_jobs.get_current_principal] = _machine_principal
    client = TestClient(app)
    monkeypatch.setattr(
        scheduled_jobs,
        "activate_scheduled_job",
        AsyncMock(side_effect=UnknownScheduledJobTypeError("Unknown scheduled job type: nope")),
    )

    response = client.post("/internal/scheduled-jobs/nope/activate")

    assert response.status_code == 404
    assert response.json() == {"detail": "Unknown scheduled job type: nope"}
