from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentflow_core.app.endpoints import cancellation
from agentflow_core.database.job_control.job_identity import async_job_id
from agentflow_core.identity.principal import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _test_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_123"),
        email="user@example.com",
        tenant_name="tenant-a",
        name="Test User",
    )


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(cancellation.router)
    app.dependency_overrides[cancellation.get_current_principal] = _test_user
    return app


class _FakeDb:
    async def get_parts_by_call_id(self, call_id: str):
        if call_id != "root_call_1":
            return []
        return [
            SimpleNamespace(
                id="agent_root_part",
                conversation_id="conv_1",
                root_call_id="root_call_1",
                part_type="agent_text",
                status="running",
            )
        ]

    async def get_conversation_parts(self, conversation_id: str, *, root_call_id: str, include_replaced: bool):
        assert conversation_id == "conv_1"
        # Cancellation passes ``include_replaced=True`` so it can flip cancel
        # tokens on rows whose turn was just cascade-replaced by a regenerate.
        assert include_replaced is True
        parts = [
            SimpleNamespace(
                id="tool_call_1",
                call_id="tool_call_1",
                root_call_id="root_call_1",
                part_type="tool_request",
                status="running",
            ),
            SimpleNamespace(
                id="sub_call_1",
                call_id="sub_call_1",
                root_call_id="root_call_1",
                part_type="sub_agent_request",
                status="queued",
            ),
            SimpleNamespace(
                id="tool_call_done",
                root_call_id="root_call_1",
                part_type="tool_request",
                status="completed",
            ),
            SimpleNamespace(
                id="other_root_tool",
                root_call_id="root_call_2",
                part_type="tool_request",
                status="running",
            ),
        ]
        return [part for part in parts if part.root_call_id == root_call_id]


def test_cancel_execution_reports_retryable_when_child_settlement_is_unavailable():
    """A delivered cancellation signal is not proof of durable child settlement."""
    app = _build_test_app()
    client = TestClient(app)
    fake_db = _FakeDb()

    with (
        patch.object(cancellation.ConversationService, "get_run_by_root_call_id", new=AsyncMock(return_value=None)),
        patch.object(cancellation, "cancel_call", new=AsyncMock(return_value=True)) as cancel_call_mock,
        patch.object(cancellation, "mark_cancelled", new=AsyncMock(return_value=True)) as mark_cancelled_mock,
        patch.object(cancellation, "get_database", new=AsyncMock(return_value=fake_db)),
        patch.object(cancellation, "ConversationPartReadStore", return_value=fake_db),
        patch.object(cancellation, "ConversationCallStore", return_value=fake_db),
        patch.object(cancellation, "get_status", new=AsyncMock(return_value=None)),
    ):
        response = client.post("/cancel/root_call_1")

    assert response.status_code == 200
    assert response.json()["success"] is True
    # This fixture has no SQL session to confirm settlement after mark_cancelled.
    assert response.json()["fully_cancelled"] is False
    assert response.json()["retryable"] is True
    assert response.json()["system_event_written"] is False
    cancel_call_mock.assert_has_awaits(
        [
            call("root_call_1", tenant="tenant-a", user_id=canonical_test_user_id("auth0|user_123")),
            call(
                async_job_id("tool", "conv_1", "tool_call_1"),
                tenant="tenant-a",
                user_id=canonical_test_user_id("auth0|user_123"),
            ),
            call(
                async_job_id("sub_agent", "conv_1", "sub_call_1"),
                tenant="tenant-a",
                user_id=canonical_test_user_id("auth0|user_123"),
            ),
        ]
    )
    mark_cancelled_mock.assert_has_awaits(
        [
            call(async_job_id("tool", "conv_1", "tool_call_1"), reason="Root execution was cancelled by user request"),
            call(
                async_job_id("sub_agent", "conv_1", "sub_call_1"), reason="Root execution was cancelled by user request"
            ),
        ]
    )
