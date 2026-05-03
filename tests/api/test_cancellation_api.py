#!/usr/bin/env python3
"""Deterministic ASGI coverage for cancellation endpoints."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from httpx import ASGITransport, AsyncClient
import pytest

from app.asgi import app
from app.endpoints import cancellation as cancellation_endpoints
from app.middleware.auth0_middleware import Auth0User, get_current_principal, get_current_user

pytestmark = [pytest.mark.api, pytest.mark.asyncio]


@pytest.fixture
async def api_client() -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.fixture
def cancellation_harness(monkeypatch):
    state: dict[str, Any] = {
        "cancel_all_calls_return": [],
        "active_calls": [],
        "cancel_call_default": False,
        "cancel_call_map": {},
        "cancel_call_calls": [],
        "is_call_active_default": False,
        "is_call_active_map": {},
        "is_call_active_calls": [],
        "job_responses": {},
        "validate_error": None,
        "validated_user_ids": [],
        "mark_cancelled_default": True,
        "mark_cancelled_map": {},
        "mark_cancelled_calls": [],
        "update_execution_status_calls": [],
        "mark_children_calls": [],
        "mark_children_result": {},
        "runs": {},
        "runs_by_conversation": {},
        "conversation_access_calls": [],
    }

    previous_user_override = app.dependency_overrides.get(get_current_user)
    previous_principal_override = app.dependency_overrides.get(get_current_principal)

    async def _current_user() -> Auth0User:
        return Auth0User(
            auth0_user_id="auth0|cancel-test-user",
            email="cancel.tester@example.com",
            tenant_name="test-tenant",
            name="Cancel Tester",
        )

    async def _cancel_all_calls(*, tenant=None, user_id=None) -> list[str]:
        state.setdefault("cancel_all_owner_args", []).append((tenant, user_id))
        return list(state["cancel_all_calls_return"])

    async def _get_active_calls(*, tenant=None, user_id=None) -> list[str]:
        state.setdefault("get_active_owner_args", []).append((tenant, user_id))
        return list(state["active_calls"])

    async def _cancel_call(call_id: str, *, tenant=None, user_id=None) -> bool:
        state["cancel_call_calls"].append(call_id)
        state.setdefault("cancel_call_owner_args", []).append((tenant, user_id))
        return bool(state["cancel_call_map"].get(call_id, state["cancel_call_default"]))

    async def _is_call_active(call_id: str) -> bool:
        state["is_call_active_calls"].append(call_id)
        value = state["is_call_active_map"].get(call_id, state["is_call_active_default"])
        if isinstance(value, list):
            if not value:
                return False
            if len(value) > 1:
                return bool(value.pop(0))
            return bool(value[0])
        return bool(value)

    def _resolve_job(task_id: str) -> dict[str, Any] | None:
        value = state["job_responses"].get(task_id)
        if isinstance(value, list):
            if not value:
                return None
            if len(value) > 1:
                return value.pop(0)
            return value[0]
        return value

    async def _get_status(task_id: str) -> dict[str, Any] | None:
        return _resolve_job(task_id)

    def _validate_async_job_access(job: dict[str, Any], user_id: str) -> dict[str, Any]:
        state["validated_user_ids"].append(user_id)
        error = state["validate_error"]
        if error is not None:
            raise error

        metadata = job.get("metadata")
        if isinstance(metadata, dict):
            return metadata

        config = job.get("config") if isinstance(job.get("config"), dict) else {}
        return {"config": config}

    async def _mark_cancelled(task_id: str) -> bool:
        state["mark_cancelled_calls"].append(task_id)
        return bool(state["mark_cancelled_map"].get(task_id, state["mark_cancelled_default"]))

    async def _update_execution_part_status(part_id: str, status: str) -> None:
        state["update_execution_status_calls"].append({"part_id": part_id, "status": status})

    async def _mark_active_execution_children_cancelled(call_id: str, *, tenant=None, user_id=None) -> int:
        state["mark_children_calls"].append(call_id)
        state.setdefault("mark_children_owner_args", []).append((tenant, user_id))
        return int(state["mark_children_result"].get(call_id, 0))

    async def _require_conversation_access(conversation_id: str, user_id: str | None = None) -> None:
        state["conversation_access_calls"].append((conversation_id, user_id))

    async def _get_run(run_id: str):
        return state["runs"].get(run_id)

    async def _list_runs(conversation_id: str, **kwargs):
        # Mirror the SQL pushdown so tests can verify the endpoint actually
        # filters by ``message_id`` instead of paginating in Python.
        runs = list(state["runs_by_conversation"].get(conversation_id, []))
        message_id = kwargs.get("message_id")
        if message_id is not None:
            runs = [run for run in runs if run.message_id == message_id]
        state.setdefault("list_runs_kwargs", []).append(kwargs)
        return runs

    async def _fast_sleep(_delay: float) -> None:
        return None

    app.dependency_overrides[get_current_user] = _current_user
    app.dependency_overrides[get_current_principal] = _current_user
    monkeypatch.setattr(cancellation_endpoints, "cancel_all_calls", _cancel_all_calls)
    monkeypatch.setattr(cancellation_endpoints, "get_active_calls", _get_active_calls)
    monkeypatch.setattr(cancellation_endpoints, "cancel_call", _cancel_call)
    monkeypatch.setattr(cancellation_endpoints, "is_call_active", _is_call_active)
    monkeypatch.setattr(cancellation_endpoints, "get_status", _get_status)
    monkeypatch.setattr(cancellation_endpoints, "validate_async_job_access", _validate_async_job_access)
    monkeypatch.setattr(cancellation_endpoints, "mark_cancelled", _mark_cancelled)
    monkeypatch.setattr(
        cancellation_endpoints.ExecutionService,
        "update_execution_part_status",
        _update_execution_part_status,
    )
    monkeypatch.setattr(
        cancellation_endpoints,
        "_mark_active_execution_children_cancelled",
        _mark_active_execution_children_cancelled,
    )
    monkeypatch.setattr(cancellation_endpoints, "require_conversation_access", _require_conversation_access)
    monkeypatch.setattr(cancellation_endpoints.ConversationService, "get_run", _get_run)
    monkeypatch.setattr(cancellation_endpoints.ConversationService, "list_runs", _list_runs)
    monkeypatch.setattr(cancellation_endpoints.asyncio, "sleep", _fast_sleep)

    try:
        yield state
    finally:
        if previous_user_override is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = previous_user_override
        if previous_principal_override is None:
            app.dependency_overrides.pop(get_current_principal, None)
        else:
            app.dependency_overrides[get_current_principal] = previous_principal_override


async def test_get_active_calls_returns_count(api_client: AsyncClient, cancellation_harness):
    cancellation_harness["active_calls"] = ["call-1", "call-2"]

    response = await api_client.get("/api/v1/cancel/active-calls")

    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "active_calls": ["call-1", "call-2"],
        "count": 2,
    }
    # Owner-scoped list — regression guard for cross-tenant disclosure.
    assert cancellation_harness["get_active_owner_args"] == [("test-tenant", "auth0|cancel-test-user")]


async def test_cancel_all_requests_every_call(api_client: AsyncClient, cancellation_harness):
    cancellation_harness["cancel_all_calls_return"] = ["call-a", "call-b"]
    cancellation_harness["mark_children_result"] = {"call-a": 2, "call-b": 0}

    response = await api_client.post("/api/v1/cancel/all")

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["cancelled_calls"] == ["call-a", "call-b"]
    assert payload["count"] == 2
    assert cancellation_harness["mark_children_calls"] == ["call-a", "call-b"]
    # Owner-scoped cancel_all — regression guard for cross-tenant DoS.
    assert cancellation_harness["cancel_all_owner_args"] == [("test-tenant", "auth0|cancel-test-user")]
    assert cancellation_harness["mark_children_owner_args"] == [
        ("test-tenant", "auth0|cancel-test-user"),
        ("test-tenant", "auth0|cancel-test-user"),
    ]


async def test_cancel_execution_sets_fully_cancelled_true(api_client: AsyncClient, cancellation_harness):
    call_id = "call-fully-cancelled"
    cancellation_harness["cancel_call_map"][call_id] = True
    cancellation_harness["is_call_active_map"][call_id] = [False]

    response = await api_client.post(f"/api/v1/cancel/{call_id}")

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["call_id"] == call_id
    assert payload["fully_cancelled"] is True
    assert cancellation_harness["mark_children_calls"] == [call_id]
    # Owner-scoped cancel — regression guard for cross-user cancellation.
    assert cancellation_harness["cancel_call_owner_args"] == [("test-tenant", "auth0|cancel-test-user")]
    assert cancellation_harness["mark_children_owner_args"] == [("test-tenant", "auth0|cancel-test-user")]


async def test_cancel_execution_can_return_not_fully_cancelled(api_client: AsyncClient, cancellation_harness):
    call_id = "call-still-active"
    cancellation_harness["cancel_call_map"][call_id] = True
    cancellation_harness["is_call_active_map"][call_id] = [True, True, True, True]

    response = await api_client.post(f"/api/v1/cancel/{call_id}")

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["fully_cancelled"] is False


async def test_cancel_execution_returns_not_found_when_call_missing(api_client: AsyncClient, cancellation_harness):
    cancellation_harness["cancel_call_default"] = False

    response = await api_client.post("/api/v1/cancel/call-missing")

    assert response.status_code == 404
    assert response.json()["detail"] == "Active call with ID 'call-missing' not found"


async def test_cancel_conversation_run_by_run_id(api_client: AsyncClient, cancellation_harness):
    run = SimpleNamespace(
        id="run-1",
        conversation_id="conv-1",
        message_id="msg-1",
        root_call_id="call-run-1",
        user_id="auth0|cancel-test-user",
        status="running",
    )
    cancellation_harness["runs"]["run-1"] = run
    cancellation_harness["cancel_call_map"]["call-run-1"] = True
    cancellation_harness["is_call_active_map"]["call-run-1"] = [False]

    response = await api_client.post("/api/v1/cancel/run/run-1")

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["run_id"] == "run-1"
    assert payload["root_call_id"] == "call-run-1"
    assert payload["fully_cancelled"] is True
    assert cancellation_harness["conversation_access_calls"] == [("conv-1", "auth0|cancel-test-user")]
    assert cancellation_harness["cancel_call_calls"] == ["call-run-1"]
    assert cancellation_harness["mark_children_calls"] == ["call-run-1"]


async def test_cancel_conversation_message_uses_newest_open_run(api_client: AsyncClient, cancellation_harness):
    older_run = SimpleNamespace(
        id="run-msg-older",
        conversation_id="conv-2",
        message_id="msg-2",
        root_call_id="call-msg-2-older",
        user_id="auth0|cancel-test-user",
        status="running",
        started_at=datetime(2026, 4, 1, 12, 0, 0),
    )
    newer_run = SimpleNamespace(
        id="run-msg",
        conversation_id="conv-2",
        message_id="msg-2",
        root_call_id="call-msg-2",
        user_id="auth0|cancel-test-user",
        status="running",
        started_at=datetime(2026, 4, 2, 12, 0, 0),
    )
    cancellation_harness["runs"]["run-msg-older"] = older_run
    cancellation_harness["runs"]["run-msg"] = newer_run
    # ``list_runs`` orders by ``updated_at`` for the inbox view; pass them in
    # that (older-first) order to confirm the endpoint re-sorts by ``started_at``.
    cancellation_harness["runs_by_conversation"]["conv-2"] = [older_run, newer_run]
    cancellation_harness["cancel_call_map"]["call-msg-2"] = True

    response = await api_client.post(
        "/api/v1/cancel/conversation-message",
        json={"conversation_id": "conv-2", "message_id": "msg-2"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["run_id"] == "run-msg"
    assert payload["status"] == "cancellation_requested"
    assert cancellation_harness["cancel_call_calls"] == ["call-msg-2"]
    # Regression guard: the endpoint must push ``message_id`` into the SQL
    # filter rather than paginating in Python. Without it, busy conversations
    # (>25 active runs) could miss the target row past the limit.
    list_kwargs = cancellation_harness["list_runs_kwargs"]
    assert list_kwargs and list_kwargs[0].get("message_id") == "msg-2"


async def test_cancel_conversation_message_finds_run_past_default_page(api_client: AsyncClient, cancellation_harness):
    """Regression: a conversation with many open runs must still surface the target message's run."""
    # Build 60 unrelated open runs plus the target row that previously fell
    # past the 25-run pagination ceiling and produced a spurious 404.
    unrelated = [
        SimpleNamespace(
            id=f"run-noise-{i}",
            conversation_id="conv-busy",
            message_id=f"msg-noise-{i}",
            root_call_id=f"call-noise-{i}",
            user_id="auth0|cancel-test-user",
            status="running",
            started_at=datetime(2026, 4, 1, 12, 0, i % 60),
        )
        for i in range(60)
    ]
    target = SimpleNamespace(
        id="run-deep",
        conversation_id="conv-busy",
        message_id="msg-target",
        root_call_id="call-deep",
        user_id="auth0|cancel-test-user",
        status="running",
        started_at=datetime(2026, 4, 2, 12, 0, 0),
    )
    cancellation_harness["runs"]["run-deep"] = target
    cancellation_harness["runs_by_conversation"]["conv-busy"] = [*unrelated, target]
    cancellation_harness["cancel_call_map"]["call-deep"] = True

    response = await api_client.post(
        "/api/v1/cancel/conversation-message",
        json={"conversation_id": "conv-busy", "message_id": "msg-target"},
    )

    assert response.status_code == 200
    assert response.json()["run_id"] == "run-deep"


async def test_cancel_conversation_run_rejects_different_user(api_client: AsyncClient, cancellation_harness):
    cancellation_harness["runs"]["run-other-user"] = SimpleNamespace(
        id="run-other-user",
        conversation_id="conv-3",
        message_id="msg-3",
        root_call_id="call-3",
        user_id="auth0|someone-else",
        status="running",
    )

    response = await api_client.post("/api/v1/cancel/run/run-other-user")

    assert response.status_code == 403
    assert response.json()["detail"] == "Not authorized to cancel this conversation run"


async def test_cancel_background_task_returns_404_when_unknown(api_client: AsyncClient, cancellation_harness):
    response = await api_client.post("/api/v1/cancel/background-task/job-missing")

    assert response.status_code == 404
    assert response.json()["detail"] == "Background task 'job-missing' not found"


async def test_cancel_background_task_surfaces_access_errors(api_client: AsyncClient, cancellation_harness):
    cancellation_harness["job_responses"]["job-1"] = {"status": "queued", "metadata": {"config": {}}}

    cancellation_harness["validate_error"] = PermissionError("not your job")
    forbidden = await api_client.post("/api/v1/cancel/background-task/job-1")
    assert forbidden.status_code == 403
    assert forbidden.json()["detail"] == "not your job"

    cancellation_harness["validate_error"] = ValueError("already finalized")
    conflict = await api_client.post("/api/v1/cancel/background-task/job-1")
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == "already finalized"


async def test_cancel_background_task_queued_updates_execution_status(api_client: AsyncClient, cancellation_harness):
    cancellation_harness["job_responses"]["job-queued"] = {
        "status": "queued",
        "metadata": {"config": {"tool_call_id": "tool-call-1"}},
    }

    response = await api_client.post("/api/v1/cancel/background-task/job-queued")

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["task_id"] == "job-queued"
    assert payload["status"] == "cancelled"
    assert cancellation_harness["mark_cancelled_calls"] == ["job-queued"]
    assert cancellation_harness["update_execution_status_calls"] == [{"part_id": "tool-call-1", "status": "cancelled"}]


async def test_cancel_background_task_queued_conflict_includes_fresh_status(
    api_client: AsyncClient, cancellation_harness
):
    cancellation_harness["job_responses"]["job-racing"] = [
        {"status": "queued", "metadata": {"config": {"tool_call_id": "tool-call-2"}}},
        {"status": "running"},
    ]
    cancellation_harness["mark_cancelled_map"]["job-racing"] = False

    response = await api_client.post("/api/v1/cancel/background-task/job-racing")

    assert response.status_code == 409
    assert response.json()["detail"] == "Background task 'job-racing' could not be cancelled from state 'running'"


async def test_cancel_background_task_running_requires_handle(api_client: AsyncClient, cancellation_harness):
    cancellation_harness["job_responses"]["job-no-handle"] = {
        "status": "running",
        "metadata": {"config": {}},
    }

    response = await api_client.post("/api/v1/cancel/background-task/job-no-handle")

    assert response.status_code == 409
    assert response.json()["detail"] == "Background task 'job-no-handle' is missing a cancellation handle"


async def test_cancel_background_task_running_requests_cancellation(api_client: AsyncClient, cancellation_harness):
    cancellation_harness["job_responses"]["job-running"] = {
        "status": "running",
        "metadata": {"config": {"tool_call_id": "tool-call-running"}},
    }
    cancellation_harness["cancel_call_map"]["tool-call-running"] = True

    response = await api_client.post("/api/v1/cancel/background-task/job-running")

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["status"] == "cancellation_requested"
    assert cancellation_harness["cancel_call_calls"] == ["tool-call-running"]


async def test_cancel_background_task_running_handles_already_cancelled(api_client: AsyncClient, cancellation_harness):
    cancellation_harness["job_responses"]["job-already-cancelled"] = [
        {"status": "running", "metadata": {"config": {"tool_call_id": "tool-call-3"}}},
        {"status": "cancelled"},
    ]
    cancellation_harness["cancel_call_map"]["tool-call-3"] = False

    response = await api_client.post("/api/v1/cancel/background-task/job-already-cancelled")

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["status"] == "cancelled"


async def test_cancel_background_task_running_conflicts_when_completed(api_client: AsyncClient, cancellation_harness):
    cancellation_harness["job_responses"]["job-completed"] = [
        {"status": "running", "metadata": {"config": {"tool_call_id": "tool-call-4"}}},
        {"status": "completed"},
    ]
    cancellation_harness["cancel_call_map"]["tool-call-4"] = False

    response = await api_client.post("/api/v1/cancel/background-task/job-completed")

    assert response.status_code == 409
    assert response.json()["detail"] == "Background task 'job-completed' is already completed and cannot be cancelled"


async def test_cancel_background_task_terminal_and_cancelled_states(api_client: AsyncClient, cancellation_harness):
    cancellation_harness["job_responses"]["job-cancelled"] = {"status": "cancelled", "metadata": {"config": {}}}
    cancellation_harness["job_responses"]["job-failed"] = {"status": "failed", "metadata": {"config": {}}}

    cancelled_response = await api_client.post("/api/v1/cancel/background-task/job-cancelled")
    assert cancelled_response.status_code == 200
    assert cancelled_response.json()["status"] == "cancelled"

    failed_response = await api_client.post("/api/v1/cancel/background-task/job-failed")
    assert failed_response.status_code == 409
    assert failed_response.json()["detail"] == "Background task 'job-failed' is already failed and cannot be cancelled"
