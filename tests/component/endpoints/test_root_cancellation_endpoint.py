from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import cancellation
from app.middleware.auth0_middleware import Auth0User


def _test_user() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|user_123",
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
    def __init__(self) -> None:
        self.updated_parts: list[str] = []
        self.updated_conversations: list[str] = []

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

    async def get_conversation_parts(self, conversation_id: str, limit=None):
        assert conversation_id == "conv_1"
        return [
            SimpleNamespace(
                id="tool_call_1",
                root_call_id="root_call_1",
                part_type="tool_request",
                status="running",
            ),
            SimpleNamespace(
                id="sub_call_1",
                root_call_id="root_call_1",
                part_type="sub_agent_request",
                status="processing",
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

    async def update_conversation_part(
        self,
        part_id: str,
        updates: dict[str, str],
        *,
        touch_conversation: bool = False,
    ):
        assert updates == {"status": "cancelled"}
        assert touch_conversation is True
        self.updated_parts.append(part_id)
        return SimpleNamespace(id=part_id, status="cancelled")

    async def update_conversation(self, conversation_id: str, updates: dict):
        assert updates == {}
        self.updated_conversations.append(conversation_id)
        return SimpleNamespace(id=conversation_id)


@pytest.mark.core
def test_cancel_execution_marks_active_child_execution_parts_cancelled():
    app = _build_test_app()
    client = TestClient(app)
    fake_db = _FakeDb()

    with (
        patch.object(cancellation, "cancel_call", new=AsyncMock(return_value=True)) as cancel_call_mock,
        patch.object(cancellation, "get_database", new=AsyncMock(return_value=fake_db)),
    ):
        response = client.post("/cancel/root_call_1")

    assert response.status_code == 200
    assert response.json()["success"] is True
    cancel_call_mock.assert_awaited_once_with("root_call_1", tenant="tenant-a", user_id="auth0|user_123")
    assert fake_db.updated_parts == ["tool_call_1", "sub_call_1"]
    assert fake_db.updated_conversations == []
