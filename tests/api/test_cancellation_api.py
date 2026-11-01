#!/usr/bin/env python3
"""Deterministic ASGI coverage for cancellation endpoints."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from httpx import ASGITransport, AsyncClient
import pytest

from app.asgi import app
from app.endpoints import cancellation as cancellation_endpoints
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal, get_current_user
from framework.models.approval_models import ApprovalRequest, ApprovalStatus
from framework.services.approval_manager import ApprovalManager
from framework.services.artifact_service import ArtifactService
from framework.services.execution_contract import build_execution_part_id
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.approval_artifacts import install_approval_artifact_store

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
        "queue_call_cancellation_return": True,
        "queue_call_cancellation_calls": [],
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
        "mark_children_confirmed": True,
        "runs": {},
        "settle_on_cancel": True,
        "runs_by_conversation": {},
        "conversation_access_calls": [],
        # Each entry maps call_id -> conversation_id so cancel paths can
        # resolve which conversation should receive the system_event row.
        "parts_by_call_id": {},
        # Root chat cancellation resolves its durable run before any parts exist.
        "runs_by_root_call_id": {},
        "run_by_root_lookup_error": None,
        "system_event_calls": [],
    }

    previous_user_override = app.dependency_overrides.get(get_current_user)
    previous_principal_override = app.dependency_overrides.get(get_current_principal)

    async def _current_user() -> AuthenticatedPrincipal:
        return authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|cancel-test-user"),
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
        accepted = bool(state["cancel_call_map"].get(call_id, state["cancel_call_default"]))
        if accepted and state["settle_on_cancel"]:
            for run in state["runs"].values():
                if run.root_call_id == call_id:
                    run.status = "cancelled"
        return accepted

    async def _queue_call_cancellation(call_id: str, *, tenant: str, user_id: str) -> bool:
        state["queue_call_cancellation_calls"].append((call_id, tenant, user_id))
        return bool(state["queue_call_cancellation_return"])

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

    async def _wait_for_call_inactive(call_id: str, *, timeout: float, poll_interval: float = 0.05) -> bool:
        del timeout, poll_interval
        for _ in range(4):
            if not await _is_call_active(call_id):
                return True
        return False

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

    async def _mark_active_execution_children_cancelled(call_id: str, *, tenant=None, user_id=None) -> bool:
        state["mark_children_calls"].append(call_id)
        state.setdefault("mark_children_owner_args", []).append((tenant, user_id))
        return bool(state["mark_children_confirmed"])

    async def _require_conversation_access(
        conversation_id: str,
        user_id: str,
        *,
        required_access_level: str = "viewer",
    ) -> None:
        state["conversation_access_calls"].append((conversation_id, user_id, required_access_level))

    async def _get_run(run_id: str):
        return state["runs"].get(run_id)

    async def _get_run_by_root_call_id(root_call_id: str):
        if state["run_by_root_lookup_error"] is not None:
            raise state["run_by_root_lookup_error"]
        return state["runs_by_root_call_id"].get(root_call_id)

    async def _list_runs(conversation_id: str, **kwargs):
        # Mirror the SQL pushdown so tests can verify the endpoint actually
        # filters by ``message_id`` instead of paginating in Python.
        runs = list(state["runs_by_conversation"].get(conversation_id, []))
        message_id = kwargs.get("message_id")
        if message_id is not None:
            runs = [run for run in runs if run.message_id == message_id]
        if kwargs.get("statuses") is not None:
            runs = [run for run in runs if run.status in kwargs["statuses"]]
        state.setdefault("list_runs_kwargs", []).append(kwargs)
        return runs

    async def _fast_sleep(_delay: float) -> None:
        return None

    async def _get_parts_by_call_id(call_id: str):
        entry = state["parts_by_call_id"].get(call_id)
        if not entry:
            return []
        # Accept either a bare ``conversation_id`` string (call is its own root,
        # the common case) or a ``(conversation_id, root_call_id)`` tuple so
        # tests can model child tool/sub-agent calls returned by
        # ``cancel_all_calls`` alongside their root.
        if isinstance(entry, tuple):
            conversation_id, root_call_id = entry
        else:
            conversation_id, root_call_id = entry, call_id
        return [SimpleNamespace(id=f"part_{call_id}", conversation_id=conversation_id, root_call_id=root_call_id)]

    class _FakeDb:
        async def get_parts_by_call_id(self, call_id: str):
            return await _get_parts_by_call_id(call_id)

    async def _get_database() -> _FakeDb:
        return _FakeDb()

    async def _add_system_event_part(
        *,
        conversation_id: str,
        content: str,
        part_id: str,
        extra_metadata=None,
        parent_call_id=None,
        root_call_id=None,
    ):
        state["system_event_calls"].append(
            {
                "conversation_id": conversation_id,
                "content": content,
                "part_id": part_id,
                "extra_metadata": extra_metadata,
                "parent_call_id": parent_call_id,
                "root_call_id": root_call_id,
            }
        )
        return SimpleNamespace(id=part_id)

    app.dependency_overrides[get_current_user] = _current_user
    app.dependency_overrides[get_current_principal] = _current_user
    monkeypatch.setattr(cancellation_endpoints, "cancel_all_calls", _cancel_all_calls)
    monkeypatch.setattr(cancellation_endpoints, "get_active_calls", _get_active_calls)
    monkeypatch.setattr(cancellation_endpoints, "cancel_call", _cancel_call)
    monkeypatch.setattr(cancellation_endpoints, "queue_call_cancellation", _queue_call_cancellation)
    monkeypatch.setattr(cancellation_endpoints, "wait_for_call_inactive", _wait_for_call_inactive)
    monkeypatch.setattr(cancellation_endpoints, "get_status", _get_status)
    monkeypatch.setattr(cancellation_endpoints, "validate_async_job_access", _validate_async_job_access)
    monkeypatch.setattr(cancellation_endpoints, "mark_cancelled", _mark_cancelled)
    monkeypatch.setattr(cancellation_endpoints, "get_database", _get_database)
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
    monkeypatch.setattr(
        cancellation_endpoints.ConversationService,
        "get_run_by_root_call_id",
        staticmethod(_get_run_by_root_call_id),
    )
    monkeypatch.setattr(cancellation_endpoints.ConversationService, "list_runs", _list_runs)
    monkeypatch.setattr(
        cancellation_endpoints.ConversationService,
        "add_system_event_part",
        staticmethod(_add_system_event_part),
    )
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
    assert cancellation_harness["get_active_owner_args"] == [
        ("test-tenant", canonical_test_user_id("auth0|cancel-test-user"))
    ]


async def test_child_cancellation_retires_pending_approvals_for_the_root(monkeypatch):
    store = install_approval_artifact_store(monkeypatch)
    manager = ApprovalManager()
    root_call_id = "call-root-with-approval"
    conversation_id = "conv-with-approval"
    user_id = canonical_test_user_id("auth0|cancel-test-user")
    execution_parts = [
        SimpleNamespace(
            id="part-running-tool",
            call_id="call-running-tool",
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            part_type="tool_request",
            status="running",
        ),
        SimpleNamespace(
            id="part-cancelled-sub-agent",
            call_id="call-cancelled-sub-agent",
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            part_type="sub_agent_request",
            status="cancelled",
        ),
        SimpleNamespace(
            id="part-pre-cancelled-projection",
            call_id="call-pre-cancelled-projection",
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            part_type="agent_text",
            status=None,
        ),
        SimpleNamespace(
            id="part-other-root",
            call_id="call-other-root",
            conversation_id=conversation_id,
            root_call_id="call-other-root",
            part_type="tool_request",
            status="running",
        ),
    ]
    approval_requests = [
        ApprovalRequest(
            id=f"approval-{part.call_id}",
            tool_id="tool-write-file",
            tool_name="Write File",
            arguments={"path": "/tmp/approval-test.txt"},
            conversation_id=conversation_id,
            user_id=user_id,
            call_id=part.call_id,
        )
        for part in execution_parts
    ]
    other_conversation_request = approval_requests[0].model_copy(
        update={"id": "approval-other-conversation", "conversation_id": "conv-other"}
    )
    for request in [*approval_requests, other_conversation_request]:
        await manager._ensure_persisted_request(request)
    # Model the live waiter winning the durable cancellation just before the
    # endpoint cleanup reads the conversation. The endpoint must still project
    # this already-cancelled approval into the timeline and attention marker.
    store[approval_requests[2].id].state["status"] = ApprovalStatus.CANCELLED.value

    concurrent_future = asyncio.get_running_loop().create_future()
    manager.pending_requests[approval_requests[1].id] = approval_requests[1]
    manager.response_futures[approval_requests[1].id] = concurrent_future
    resolve_request = manager._resolve_request

    async def _resolve_with_concurrent_winner(request: ApprovalRequest, response):
        if request.id != approval_requests[1].id:
            return await resolve_request(request, response)

        async def _finish_resolution():
            await manager._persist_response_state(request, response, request_already_persisted=True)
            concurrent_future.set_result(response)

        asyncio.create_task(_finish_resolution())
        return None

    artifact_lookups: list[str | None] = []
    approval_notifications: list[str] = []
    interaction_events: list[dict[str, Any]] = []
    resolved_marker_ids: list[str] = []
    list_approval_artifacts = ArtifactService.get_artifacts_by_type

    async def _counted_list_approval_artifacts(artifact_type: str, conversation_id: str | None = None):
        artifact_lookups.append(conversation_id)
        return await list_approval_artifacts(artifact_type, conversation_id=conversation_id)

    class _FakeDb:
        async def get_parts_by_call_id(self, call_id: str):
            assert call_id == root_call_id
            return [execution_parts[0]]

        async def get_conversation_parts(self, requested_conversation_id: str, **_kwargs):
            assert requested_conversation_id == conversation_id
            return execution_parts

        async def update_conversation_part(self, part_id: str, _updates: dict, **_kwargs):
            return next(part for part in execution_parts if part.id == part_id)

    async def _get_database():
        return _FakeDb()

    async def _cancel_call(_call_id: str, **_kwargs):
        return True

    async def _mark_cancelled(_task_id: str, **_kwargs):
        return True

    async def _notify_approval_owner(*, request: ApprovalRequest, **_kwargs):
        approval_notifications.append(request.id)
        return True

    async def _reserve_seq_block(requested_conversation_id: str, block_size: int | None = None):
        assert requested_conversation_id == conversation_id
        assert block_size == 3
        return 20

    async def _record_interaction_event(**kwargs):
        interaction_events.append(kwargs)

    async def _resolve_marker(marker_id: str):
        resolved_marker_ids.append(marker_id)

    monkeypatch.setattr(cancellation_endpoints, "get_database", _get_database)
    monkeypatch.setattr(cancellation_endpoints, "cancel_call", _cancel_call)
    monkeypatch.setattr(cancellation_endpoints, "mark_cancelled", _mark_cancelled)
    monkeypatch.setattr(cancellation_endpoints, "get_approval_manager", lambda: manager)
    monkeypatch.setattr(manager, "_resolve_request", _resolve_with_concurrent_winner)
    monkeypatch.setattr(ArtifactService, "get_artifacts_by_type", _counted_list_approval_artifacts)
    monkeypatch.setattr(manager.redis_coordination, "respond", _notify_approval_owner)
    monkeypatch.setattr(
        cancellation_endpoints.ConversationService,
        "reserve_conversation_part_seq_block",
        _reserve_seq_block,
    )
    monkeypatch.setattr(
        cancellation_endpoints.ExecutionService,
        "record_interaction_event",
        _record_interaction_event,
    )
    monkeypatch.setattr(cancellation_endpoints.ConversationService, "resolve_marker", _resolve_marker)

    await cancellation_endpoints._mark_active_execution_children_cancelled(
        root_call_id,
        tenant="test-tenant",
        user_id=user_id,
    )

    assert artifact_lookups == [conversation_id]
    assert approval_notifications == [approval_requests[0].id]
    assert store[approval_requests[0].id].state["status"] == ApprovalStatus.CANCELLED.value
    assert store[approval_requests[1].id].state["status"] == ApprovalStatus.CANCELLED.value
    assert store[approval_requests[2].id].state["status"] == ApprovalStatus.CANCELLED.value
    assert store[approval_requests[3].id].state["status"] == ApprovalStatus.PENDING.value
    assert store[other_conversation_request.id].state["status"] == ApprovalStatus.PENDING.value
    assert {event["payload"]["id"] for event in interaction_events} == {
        approval_requests[0].id,
        approval_requests[1].id,
        approval_requests[2].id,
    }
    assert {event["event_type"] for event in interaction_events} == {"approval_cancelled"}
    assert set(resolved_marker_ids) == {
        cancellation_endpoints.conversation_interaction_marker_id(
            conversation_id,
            "needs_approval",
            approval_requests[index].id,
        )
        for index in (0, 1, 2)
    }


async def test_cancel_all_requests_every_call(api_client: AsyncClient, cancellation_harness):
    cancellation_harness["cancel_all_calls_return"] = ["call-a", "call-b"]
    response = await api_client.post("/api/v1/cancel/all")

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["cancelled_calls"] == ["call-a", "call-b"]
    assert payload["count"] == 2
    assert cancellation_harness["mark_children_calls"] == ["call-a", "call-b"]
    # Owner-scoped cancel_all — regression guard for cross-tenant DoS.
    assert cancellation_harness["cancel_all_owner_args"] == [
        ("test-tenant", canonical_test_user_id("auth0|cancel-test-user"))
    ]
    assert cancellation_harness["mark_children_owner_args"] == [
        ("test-tenant", canonical_test_user_id("auth0|cancel-test-user")),
        ("test-tenant", canonical_test_user_id("auth0|cancel-test-user")),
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
    assert cancellation_harness["cancel_call_owner_args"] == [
        ("test-tenant", canonical_test_user_id("auth0|cancel-test-user"))
    ]
    assert cancellation_harness["mark_children_owner_args"] == [
        ("test-tenant", canonical_test_user_id("auth0|cancel-test-user"))
    ]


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
        user_id=canonical_test_user_id("auth0|cancel-test-user"),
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
    assert cancellation_harness["conversation_access_calls"] == [
        ("conv-1", canonical_test_user_id("auth0|cancel-test-user"), "editor")
    ]
    assert cancellation_harness["cancel_call_calls"] == ["call-run-1"]
    assert cancellation_harness["mark_children_calls"] == ["call-run-1"]


async def test_cancel_conversation_message_uses_newest_run_and_retries_same_terminal_run(
    api_client: AsyncClient, cancellation_harness
):
    older_run = SimpleNamespace(
        id="run-msg-older",
        conversation_id="conv-2",
        message_id="msg-2",
        root_call_id="call-msg-2-older",
        user_id=canonical_test_user_id("auth0|cancel-test-user"),
        status="running",
        started_at=datetime(2026, 4, 1, 12, 0, 0),
    )
    newer_run = SimpleNamespace(
        id="run-msg",
        conversation_id="conv-2",
        message_id="msg-2",
        root_call_id="call-msg-2",
        user_id=canonical_test_user_id("auth0|cancel-test-user"),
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
    assert payload["status"] == "cancelled"
    assert cancellation_harness["cancel_call_calls"] == ["call-msg-2"]
    assert cancellation_harness["conversation_access_calls"] == [
        ("conv-2", canonical_test_user_id("auth0|cancel-test-user"), "editor")
    ]
    # Regression guard: the endpoint must push ``message_id`` into the SQL
    # filter rather than paginating in Python. Without it, busy conversations
    # (>25 active runs) could miss the target row past the limit.
    list_kwargs = cancellation_harness["list_runs_kwargs"]
    assert list_kwargs and list_kwargs[0].get("message_id") == "msg-2"

    repeated = await api_client.post(
        "/api/v1/cancel/conversation-message",
        json={"conversation_id": "conv-2", "message_id": "msg-2"},
    )
    assert repeated.status_code == 200
    assert repeated.json()["run_id"] == "run-msg"
    assert repeated.json()["fully_cancelled"] is True
    assert cancellation_harness["cancel_call_calls"] == ["call-msg-2"]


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
            user_id=canonical_test_user_id("auth0|cancel-test-user"),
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
        user_id=canonical_test_user_id("auth0|cancel-test-user"),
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
        user_id=canonical_test_user_id("auth0|someone-else"),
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
        "metadata": {"config": {"tool_call_id": "tool-call-1", "conversation_id": "conv-queued"}},
    }

    response = await api_client.post("/api/v1/cancel/background-task/job-queued")

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["task_id"] == "job-queued"
    assert payload["status"] == "cancelled"
    assert cancellation_harness["mark_cancelled_calls"] == ["job-queued"]
    assert cancellation_harness["update_execution_status_calls"] == [
        {"part_id": build_execution_part_id("conv-queued", "tool-call-1"), "status": "cancelled"}
    ]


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


# --- user_cancellation system_event coverage ---------------------------------
#
# These tests assert the durable cancellation event contract that lets the
# agent's next turn — and the SPA timeline on cold reload — see structured
# proof that the user cancelled an in-flight execution.


async def test_cancel_execution_writes_user_cancellation_system_event(api_client: AsyncClient, cancellation_harness):
    call_id = "call-fully-cancelled"
    cancellation_harness["cancel_call_map"][call_id] = True
    cancellation_harness["is_call_active_map"][call_id] = [False]
    cancellation_harness["parts_by_call_id"][call_id] = "conv-cancel-1"

    response = await api_client.post(f"/api/v1/cancel/{call_id}")

    assert response.status_code == 200
    # The cancel response surfaces whether the durable event was written so
    # the SPA can decide whether to keep its in-memory synthesized pill.
    assert response.json()["system_event_written"] is True
    events = cancellation_harness["system_event_calls"]
    assert len(events) == 1
    event = events[0]
    assert event["conversation_id"] == "conv-cancel-1"
    # The event is stored at the top level of the conversation so the SPA
    # timeline can render it — nesting it under the cancelled call hides it
    # because ``timeline_service._extract_system_events`` only walks root parts.
    assert event["parent_call_id"] is None
    assert event["root_call_id"] is None
    assert event["part_id"].startswith(f"user_cancel_{call_id}_")
    # Content is wrapped in the canonical ``<system_events><user_cancellation>``
    # envelope so ``conversation_memory._is_system_event_message`` treats it as
    # a system event (not a user turn) during pruning/summarization.
    assert "<system_events>" in event["content"]
    assert "<user_cancellation>" in event["content"]
    # The LLM-visible body never includes the auth0 sub — that lives only on
    # ``extra_metadata.triggered_by_user_id`` for auditing.
    assert "auth0|" not in event["content"]
    assert "User cancelled the in-flight execution" in event["content"]
    assert call_id in event["content"]
    assert event["extra_metadata"]["trigger_type"] == "user_cancellation"
    assert event["extra_metadata"]["trigger_display"] == "User cancelled execution"
    assert event["extra_metadata"]["scope"] == "call"
    assert event["extra_metadata"]["cancelled_call_ids"] == [call_id]
    assert event["extra_metadata"]["triggered_by_user_id"] == canonical_test_user_id("auth0|cancel-test-user")
    assert event["extra_metadata"]["root_call_id"] == call_id


async def test_cancel_execution_skips_event_when_conversation_unresolvable(
    api_client: AsyncClient, cancellation_harness
):
    """Non-chat execution can stop without a conversation to hold its notice."""
    call_id = "call-orphan"
    cancellation_harness["cancel_call_map"][call_id] = True
    cancellation_harness["is_call_active_map"][call_id] = [False]

    response = await api_client.post(f"/api/v1/cancel/{call_id}")

    assert response.status_code == 200
    # No conversation to write to → no event → SPA must keep its synthesized pill.
    assert response.json()["system_event_written"] is False
    assert cancellation_harness["system_event_calls"] == []


async def test_cancel_execution_resolves_conversation_via_run_when_no_parts_yet(
    api_client: AsyncClient, cancellation_harness
):
    """Stop before the first text part still persists the run's cancellation notice."""
    call_id = "call-cold-cancel"
    cancellation_harness["cancel_call_map"][call_id] = True
    cancellation_harness["is_call_active_map"][call_id] = [False]
    cancellation_harness["runs_by_root_call_id"][call_id] = SimpleNamespace(
        id="run-cold",
        conversation_id="conv-cold",
        message_id="msg-cold",
        root_call_id=call_id,
        user_id=canonical_test_user_id("auth0|cancel-test-user"),
        status="running",
    )

    cancellation_harness["runs"]["run-cold"] = cancellation_harness["runs_by_root_call_id"][call_id]

    response = await api_client.post(f"/api/v1/cancel/{call_id}")

    assert response.status_code == 200
    assert response.json()["system_event_written"] is True
    events = cancellation_harness["system_event_calls"]
    assert len(events) == 1
    event = events[0]
    assert event["conversation_id"] == "conv-cold"
    assert event["extra_metadata"]["scope"] == "run"
    assert event["extra_metadata"]["cancelled_call_ids"] == [call_id]


async def test_cancel_execution_swallows_system_event_timeouts(
    api_client: AsyncClient, cancellation_harness, monkeypatch
):
    """A slow database write must not block the cancel response — the helper
    wraps the durable write in ``asyncio.wait_for`` and logs a warning on
    timeout. The cancel response still succeeds with ``system_event_written``
    set to false, and the dedicated timeout log record fires so SREs can alert
    distinctly from generic write failures.

    ``EnhancedLogger`` sets ``propagate=False`` on its internal
    ``agent_framework`` logger so pytest's ``caplog`` fixture (which attaches
    to the root logger) never sees these records. We attach a list handler
    directly to the framework logger for the duration of the test.
    """
    import asyncio as _asyncio
    import logging

    call_id = "call-slow-db"
    cancellation_harness["cancel_call_map"][call_id] = True
    cancellation_harness["is_call_active_map"][call_id] = [False]
    cancellation_harness["parts_by_call_id"][call_id] = "conv-slow"

    # Pin the inner coroutine to an ``asyncio.Event`` we never set so the
    # write awaits the event indefinitely — ``asyncio.wait_for``'s timeout is
    # the only thing that can unwind it. Distinguishes the timeout path from a
    # generic exception path (covered by ``test_cancel_execution_swallows_system_event_failures``).
    hang_gate = _asyncio.Event()
    awaited_calls: list[bool] = []

    async def _hang(*_args, **_kwargs):
        awaited_calls.append(True)
        await hang_gate.wait()
        return None

    monkeypatch.setattr(
        cancellation_endpoints.ConversationService,
        "add_system_event_part",
        staticmethod(_hang),
    )
    # Slam the timeout down so the test runs in milliseconds, not seconds.
    monkeypatch.setattr(cancellation_endpoints, "_SYSTEM_EVENT_WRITE_TIMEOUT_SECONDS", 0.05)

    captured_records: list[logging.LogRecord] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured_records.append(record)

    handler = _ListHandler(level=logging.WARNING)
    target_logger = logging.getLogger("agent_framework")
    prior_level = target_logger.level
    target_logger.addHandler(handler)
    target_logger.setLevel(logging.WARNING)
    try:
        response = await api_client.post(f"/api/v1/cancel/{call_id}")
    finally:
        target_logger.removeHandler(handler)
        target_logger.setLevel(prior_level)

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    # The SPA reads this to skip its refresh-replace step when the durable
    # write was never persisted — the in-memory synthesized pill is the only
    # surviving signal.
    assert payload["system_event_written"] is False
    # The write was actually entered (otherwise the timeout path is vacuous).
    assert awaited_calls == [True]
    # The dedicated timeout log record fires — a generic write failure would
    # produce ``user_cancellation_event_write_failed`` instead.
    timeout_logs = [
        record
        for record in captured_records
        if getattr(record, "event", None) == "user_cancellation_event_write_timeout"
    ]
    assert len(timeout_logs) == 1, (
        f"Expected exactly one user_cancellation_event_write_timeout log record, got {len(timeout_logs)}: "
        f"{[(r.getMessage(), getattr(r, 'event', None)) for r in captured_records]}"
    )


async def test_cancel_execution_swallows_system_event_failures(
    api_client: AsyncClient, cancellation_harness, monkeypatch
):
    call_id = "call-helper-explodes"
    cancellation_harness["cancel_call_map"][call_id] = True
    cancellation_harness["is_call_active_map"][call_id] = [False]
    cancellation_harness["parts_by_call_id"][call_id] = "conv-explode"

    async def _boom(*_args, **_kwargs):
        raise RuntimeError("write failed")

    monkeypatch.setattr(
        cancellation_endpoints.ConversationService,
        "add_system_event_part",
        staticmethod(_boom),
    )

    response = await api_client.post(f"/api/v1/cancel/{call_id}")

    # Cancel response stays successful even when the durable event write blows up.
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    # The SPA reads this to skip its refresh-replace step when the durable
    # write was never persisted.
    assert payload["system_event_written"] is False


async def test_cancel_conversation_run_writes_run_scoped_event(api_client: AsyncClient, cancellation_harness):
    run = SimpleNamespace(
        id="run-event-1",
        conversation_id="conv-run",
        message_id="msg-run",
        root_call_id="call-run",
        user_id=canonical_test_user_id("auth0|cancel-test-user"),
        status="running",
    )
    cancellation_harness["runs"]["run-event-1"] = run
    cancellation_harness["cancel_call_map"]["call-run"] = True
    cancellation_harness["is_call_active_map"]["call-run"] = [False]

    response = await api_client.post("/api/v1/cancel/run/run-event-1")

    assert response.status_code == 200
    assert response.json()["system_event_written"] is True
    events = cancellation_harness["system_event_calls"]
    assert len(events) == 1
    event = events[0]
    assert event["conversation_id"] == "conv-run"
    # Run-scope cancellations also write at the top level so the SPA timeline
    # can surface them — ``extra_metadata.root_call_id`` retains the link for
    # audit / structured downstream use.
    assert event["parent_call_id"] is None
    assert event["root_call_id"] is None
    assert event["extra_metadata"]["root_call_id"] == "call-run"
    assert event["extra_metadata"]["trigger_type"] == "user_cancellation"
    assert event["extra_metadata"]["trigger_display"] == "User cancelled conversation run"
    assert event["extra_metadata"]["scope"] == "run"
    assert event["extra_metadata"]["cancelled_call_ids"] == ["call-run"]
    assert event["extra_metadata"]["run_id"] == "run-event-1"
    assert event["part_id"] == "user_cancel_run_run-event-1"
    assert "<user_cancellation>" in event["content"]
    assert "auth0|" not in event["content"]
    assert "User cancelled the in-flight conversation run" in event["content"]
    assert "call-run" in event["content"]


async def test_cancel_all_emits_one_event_per_affected_conversation(api_client: AsyncClient, cancellation_harness):
    cancellation_harness["cancel_all_calls_return"] = ["call-x1", "call-x2", "call-y1"]
    cancellation_harness["parts_by_call_id"] = {
        "call-x1": "conv-x",
        "call-x2": "conv-x",
        "call-y1": "conv-y",
    }

    response = await api_client.post("/api/v1/cancel/all")

    assert response.status_code == 200
    # Both per-conversation events succeeded → the aggregate flag is true.
    assert response.json()["system_event_written"] is True
    events = cancellation_harness["system_event_calls"]
    assert len(events) == 2
    by_conv = {e["conversation_id"]: e for e in events}
    assert set(by_conv) == {"conv-x", "conv-y"}
    assert by_conv["conv-x"]["extra_metadata"]["cancelled_call_ids"] == ["call-x1", "call-x2"]
    assert by_conv["conv-x"]["extra_metadata"]["scope"] == "all"
    assert by_conv["conv-x"]["root_call_id"] is None
    assert by_conv["conv-y"]["extra_metadata"]["cancelled_call_ids"] == ["call-y1"]
    assert by_conv["conv-y"]["extra_metadata"]["scope"] == "all"


async def test_cancel_all_collapses_child_call_ids_under_their_root(api_client: AsyncClient, cancellation_harness):
    """``cancel_all_calls`` returns every registered call_id — including child
    tool/sub-agent calls that ``register_call`` themselves alongside the root
    MainAgent call. The event's ``cancelled_call_ids`` must list only the
    actual roots, with each root deduplicated even when several of its
    children appear in the return."""
    cancellation_harness["cancel_all_calls_return"] = [
        "call-root-a",
        "child-of-a-tool",
        "child-of-a-subagent",
        "call-root-b",
    ]
    cancellation_harness["parts_by_call_id"] = {
        "call-root-a": ("conv-multi", "call-root-a"),
        "child-of-a-tool": ("conv-multi", "call-root-a"),
        "child-of-a-subagent": ("conv-multi", "call-root-a"),
        "call-root-b": ("conv-multi", "call-root-b"),
    }

    response = await api_client.post("/api/v1/cancel/all")

    assert response.status_code == 200
    events = cancellation_harness["system_event_calls"]
    # Both roots and all children resolve to the same conversation, so we
    # write a single event containing only the deduplicated roots.
    assert len(events) == 1
    event = events[0]
    assert event["conversation_id"] == "conv-multi"
    assert event["extra_metadata"]["cancelled_call_ids"] == ["call-root-a", "call-root-b"]
    assert "child-of-a-tool" not in event["extra_metadata"]["cancelled_call_ids"]
    assert "child-of-a-subagent" not in event["extra_metadata"]["cancelled_call_ids"]


async def test_cancel_conversation_message_emits_run_scoped_event(api_client: AsyncClient, cancellation_harness):
    """Cancelling by conversation/message resolves to a run cancel and emits scope='run'."""
    run = SimpleNamespace(
        id="run-via-message",
        conversation_id="conv-via-msg",
        message_id="msg-via",
        root_call_id="call-via-msg",
        user_id=canonical_test_user_id("auth0|cancel-test-user"),
        status="running",
        started_at=datetime(2026, 5, 14, 12, 0, 0),
    )
    cancellation_harness["runs"]["run-via-message"] = run
    cancellation_harness["runs_by_conversation"]["conv-via-msg"] = [run]
    cancellation_harness["cancel_call_map"]["call-via-msg"] = True

    response = await api_client.post(
        "/api/v1/cancel/conversation-message",
        json={"conversation_id": "conv-via-msg", "message_id": "msg-via"},
    )

    assert response.status_code == 200
    assert response.json()["system_event_written"] is True
    events = cancellation_harness["system_event_calls"]
    assert len(events) == 1
    event = events[0]
    # The underlying mechanism is the run cancel, so the scope reflects that.
    assert event["extra_metadata"]["scope"] == "run"
    assert event["extra_metadata"]["run_id"] == "run-via-message"
    assert event["conversation_id"] == "conv-via-msg"


async def test_cancel_execution_event_part_id_is_deterministic_within_millisecond(
    api_client: AsyncClient, cancellation_harness, monkeypatch
):
    """Two cancels of the same root within the same epoch millisecond produce
    the same part_id, so ``add_system_event_part``'s UPSERT path collapses them
    into a single row. Sub-second precision was needed because a single
    epoch-second window let double-clicks coalesce onto one row and lose the
    first event's ``cancelled_call_ids`` payload."""
    call_id = "call-idempotent"
    cancellation_harness["cancel_call_map"][call_id] = True
    cancellation_harness["is_call_active_map"][call_id] = [False, False]
    cancellation_harness["parts_by_call_id"][call_id] = "conv-idempotent"

    fixed_now = datetime(2026, 5, 14, 12, 34, 56, 789000)
    monkeypatch.setattr(cancellation_endpoints, "utc_now_naive", lambda: fixed_now)

    first = await api_client.post(f"/api/v1/cancel/{call_id}")
    second = await api_client.post(f"/api/v1/cancel/{call_id}")

    assert first.status_code == 200
    assert second.status_code == 200
    events = cancellation_harness["system_event_calls"]
    assert len(events) == 2
    assert events[0]["part_id"] == events[1]["part_id"]
    assert events[0]["part_id"] == f"user_cancel_{call_id}_{int(fixed_now.timestamp() * 1000)}"


async def test_cancel_execution_event_part_id_distinguishes_across_milliseconds(
    api_client: AsyncClient, cancellation_harness, monkeypatch
):
    """Two cancels of the same root one millisecond apart get distinct part_ids,
    so the second event is a new row rather than overwriting the first via UPSERT.
    Within-1ms still coalesces (covered above) — within-1s no longer does."""
    call_id = "call-double-click"
    cancellation_harness["cancel_call_map"][call_id] = True
    cancellation_harness["is_call_active_map"][call_id] = [False, False]
    cancellation_harness["parts_by_call_id"][call_id] = "conv-double-click"

    fixed_times = iter(
        [
            datetime(2026, 5, 14, 12, 34, 56, 100000),
            datetime(2026, 5, 14, 12, 34, 56, 101000),
        ]
    )

    monkeypatch.setattr(cancellation_endpoints, "utc_now_naive", lambda: next(fixed_times))

    first = await api_client.post(f"/api/v1/cancel/{call_id}")
    second = await api_client.post(f"/api/v1/cancel/{call_id}")

    assert first.status_code == 200
    assert second.status_code == 200
    events = cancellation_harness["system_event_calls"]
    assert len(events) == 2
    assert events[0]["part_id"] != events[1]["part_id"]


async def test_cancel_all_system_event_written_false_when_any_write_fails(
    api_client: AsyncClient, cancellation_harness, monkeypatch
):
    """``cancel_all`` writes one event per affected conversation. If ANY of
    those writes fails (or times out), the aggregate ``system_event_written``
    flag must be ``False`` — the SPA needs to keep its synthesized pill for
    every affected conversation because at least one is missing the durable
    signal."""
    cancellation_harness["cancel_all_calls_return"] = ["call-ok", "call-explode"]
    cancellation_harness["parts_by_call_id"] = {
        "call-ok": "conv-ok",
        "call-explode": "conv-explode",
    }
    attempted_conversations: list[str] = []

    async def _add_with_partial_failure(*, conversation_id, **_kwargs):
        attempted_conversations.append(conversation_id)
        if conversation_id == "conv-explode":
            raise RuntimeError("simulated write failure")
        return SimpleNamespace(id="ok")

    monkeypatch.setattr(
        cancellation_endpoints.ConversationService,
        "add_system_event_part",
        staticmethod(_add_with_partial_failure),
    )

    response = await api_client.post("/api/v1/cancel/all")

    assert response.status_code == 200
    # One conversation succeeded, one failed → aggregate flag is ``False``.
    assert response.json()["system_event_written"] is False
    # Both writes were attempted (no short-circuit on the first failure).
    assert set(attempted_conversations) == {"conv-ok", "conv-explode"}


@pytest.mark.parametrize("route", ["run", "call"])
async def test_chat_stop_confirmation_waits_for_durable_status_and_retry_is_idempotent(
    api_client: AsyncClient, cancellation_harness, route
):
    run = SimpleNamespace(
        id="run-pending",
        conversation_id="conv-pending",
        message_id="msg-pending",
        root_call_id="call-pending",
        user_id=canonical_test_user_id("auth0|cancel-test-user"),
        status="running",
    )
    cancellation_harness["runs"][run.id] = run
    cancellation_harness["runs_by_root_call_id"][run.root_call_id] = run
    cancellation_harness["cancel_call_map"][run.root_call_id] = True
    cancellation_harness["settle_on_cancel"] = False
    # Registry deregistration is deliberately ahead of durable finalization.
    cancellation_harness["is_call_active_map"][run.root_call_id] = [False]
    path = f"/api/v1/cancel/run/{run.id}" if route == "run" else f"/api/v1/cancel/{run.root_call_id}"
    pending = await api_client.post(path)
    assert pending.status_code == 200
    assert pending.json()["status"] == "cancellation_requested"
    assert pending.json()["fully_cancelled"] is False
    assert pending.json()["system_event_written"] is False
    assert cancellation_harness["system_event_calls"] == []

    run.status = "cancelled"
    confirmed = await api_client.post(path)
    retry = await api_client.post(path)
    assert confirmed.status_code == retry.status_code == 200
    assert confirmed.json()["fully_cancelled"] is True
    assert confirmed.json()["status"] == "cancelled"
    assert cancellation_harness["cancel_call_calls"] == [run.root_call_id]
    events = cancellation_harness["system_event_calls"]
    assert [event["part_id"] for event in events] == ["user_cancel_run_run-pending"] * 2


@pytest.mark.parametrize("initial_status", ["cancelled", "running"])
async def test_chat_stop_confirmation_waits_for_child_execution_convergence(
    api_client: AsyncClient, cancellation_harness, monkeypatch, initial_status
):
    run = SimpleNamespace(
        id="run-child-pending",
        conversation_id="conv-child-pending",
        message_id="msg-child-pending",
        root_call_id="call-child-pending",
        user_id=canonical_test_user_id("auth0|cancel-test-user"),
        status=initial_status,
    )
    cancellation_harness["runs"][run.id] = run
    cancellation_harness["mark_children_confirmed"] = False
    if initial_status == "running":

        async def finish_during_cancel(*_args, **_kwargs):
            run.status = "cancelled"
            return False

        monkeypatch.setattr(cancellation_endpoints, "cancel_call", finish_during_cancel)

    pending = await api_client.post(f"/api/v1/cancel/run/{run.id}")

    assert pending.status_code == 200
    assert pending.json()["fully_cancelled"] is False
    assert pending.json()["retryable"] is True
    assert pending.json()["system_event_written"] is False

    cancellation_harness["mark_children_confirmed"] = True
    confirmed = await api_client.post(f"/api/v1/cancel/run/{run.id}")
    assert confirmed.status_code == 200
    assert confirmed.json()["fully_cancelled"] is True
    assert confirmed.json()["retryable"] is False


@pytest.mark.parametrize("route", ["run", "call"])
async def test_chat_stop_retry_stays_pending_after_registry_deregistration(
    api_client: AsyncClient, cancellation_harness, route
):
    run = SimpleNamespace(
        id="run-deregistered",
        conversation_id="conv-deregistered",
        message_id="msg-deregistered",
        root_call_id="call-deregistered",
        user_id=canonical_test_user_id("auth0|cancel-test-user"),
        status="running",
    )
    cancellation_harness["runs"][run.id] = run
    cancellation_harness["runs_by_root_call_id"][run.root_call_id] = run
    cancellation_harness["cancel_call_map"][run.root_call_id] = False
    path = f"/api/v1/cancel/run/{run.id}" if route == "run" else f"/api/v1/cancel/{run.root_call_id}"

    response = await api_client.post(path)

    assert response.status_code == 200
    assert response.json()["status"] == "cancellation_requested"
    assert response.json()["fully_cancelled"] is False
    assert response.json()["retryable"] is True
    assert response.json()["system_event_written"] is False

    assert cancellation_harness["queue_call_cancellation_calls"] == [
        (run.root_call_id, "test-tenant", canonical_test_user_id("auth0|cancel-test-user"))
    ]


async def test_root_call_cancel_still_signals_registry_when_run_lookup_fails(
    api_client: AsyncClient, cancellation_harness
):
    cancellation_harness["run_by_root_lookup_error"] = RuntimeError("database unavailable")
    cancellation_harness["cancel_call_map"]["call-db-outage"] = True

    response = await api_client.post("/api/v1/cancel/call-db-outage")

    assert response.status_code == 200
    assert response.json()["status"] == "cancellation_requested"
    assert response.json()["fully_cancelled"] is False
    assert response.json()["system_event_written"] is False
    assert cancellation_harness["cancel_call_calls"] == ["call-db-outage"]


async def test_root_call_cancel_returns_unavailable_when_no_delivery_can_be_confirmed(
    api_client: AsyncClient, cancellation_harness
):
    cancellation_harness["run_by_root_lookup_error"] = RuntimeError("database unavailable")

    response = await api_client.post("/api/v1/cancel/call-db-and-registry-outage")

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Cancellation delivery for call 'call-db-and-registry-outage' is temporarily unavailable"
    }
    assert cancellation_harness["system_event_calls"] == []


@pytest.mark.parametrize("fails_during_cancel", [False, True])
async def test_chat_stop_does_not_report_failed_run_as_cancelled(
    api_client: AsyncClient, cancellation_harness, monkeypatch, fails_during_cancel
):
    run = SimpleNamespace(
        id="failed-run",
        conversation_id="conv",
        message_id="msg",
        root_call_id="failed-call",
        user_id=canonical_test_user_id("auth0|cancel-test-user"),
        status="running" if fails_during_cancel else "failed",
    )
    cancellation_harness["runs"][run.id] = run
    if fails_during_cancel:

        async def fail_during_cancel(*args, **kwargs):
            run.status = "failed"
            return True

        monkeypatch.setattr(cancellation_endpoints, "cancel_call", fail_during_cancel)
    response = await api_client.post(f"/api/v1/cancel/run/{run.id}")
    assert response.status_code == 409
    if not fails_during_cancel:
        assert cancellation_harness["cancel_call_calls"] == []
    assert cancellation_harness["system_event_calls"] == []
