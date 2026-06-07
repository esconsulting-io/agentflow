"""Tests for the /memories endpoint surface."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import memory
from app.middleware.auth0_middleware import Auth0User

pytestmark = [pytest.mark.core, pytest.mark.unit]

TEST_MEMORY_ID = "00000000-0000-4000-8000-000000000001"


def _build_test_app(current_user_dependency):
    app = FastAPI()
    app.include_router(memory.router)
    app.dependency_overrides[memory.get_current_user] = current_user_dependency
    return app


def _test_user() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|user_test",
        email="test@example.com",
        tenant_name="tenant-a",
        name="Test User",
    )


def _make_memory(
    kind: str = "core",
    content: str = "likes Python",
    *,
    scope: str = "user",
    agent_id: str | None = None,
) -> SimpleNamespace:
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=TEST_MEMORY_ID,
        kind=kind,
        content=content,
        scope=scope,
        agent_id=agent_id,
        owner_user_id="auth0|user_test",
        created_at=now,
        updated_at=now,
    )


def test_list_memories_returns_empty_list_for_new_user():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    with patch.object(memory, "list_memories_service", new=AsyncMock(return_value=[])) as mock_list:
        response = client.get("/memories")

    assert response.status_code == 200
    assert response.json() == []
    mock_list.assert_awaited_once_with("auth0|user_test", scope="user", agent_id=None, kind=None)


def test_list_memories_returns_core_and_archival_rows():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    with patch.object(
        memory,
        "list_memories_service",
        new=AsyncMock(return_value=[_make_memory("core", "core fact"), _make_memory("archival", "archival fact")]),
    ):
        response = client.get("/memories")

    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 2
    assert {item["kind"] for item in payload} == {"core", "archival"}
    assert {item["scope"] for item in payload} == {"user"}


def test_create_memory_delegates_to_service():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    new_memory = _make_memory("core", "new fact")

    with patch.object(memory, "create_memory", new=AsyncMock(return_value=new_memory)) as mock_create:
        response = client.post("/memories", json={"kind": "core", "content": "new fact"})

    assert response.status_code == 201
    assert response.json()["content"] == "new fact"
    mock_create.assert_awaited_once_with("auth0|user_test", "new fact", "core", scope="user", agent_id=None)


def test_create_agent_memory_delegates_scope_to_service():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    new_memory = _make_memory("archival", "agent fact", scope="agent", agent_id="agent-x")

    with patch.object(memory, "create_memory", new=AsyncMock(return_value=new_memory)) as mock_create:
        response = client.post(
            "/memories",
            json={"kind": "archival", "content": "agent fact", "scope": "agent", "agent_id": "agent-x"},
        )

    assert response.status_code == 201
    assert response.json()["scope"] == "agent"
    assert response.json()["agent_id"] == "agent-x"
    mock_create.assert_awaited_once_with("auth0|user_test", "agent fact", "archival", scope="agent", agent_id="agent-x")


def test_patch_memory_updates_existing_row():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    updated = _make_memory("archival", "updated fact")

    with patch.object(memory, "update_memory", new=AsyncMock(return_value=updated)) as mock_update:
        response = client.patch(f"/memories/{TEST_MEMORY_ID}", json={"kind": "archival", "content": "updated fact"})

    assert response.status_code == 200
    assert response.json()["kind"] == "archival"
    mock_update.assert_awaited_once_with(
        "auth0|user_test",
        TEST_MEMORY_ID,
        content="updated fact",
        kind="archival",
    )


def test_patch_memory_returns_404_for_missing_row():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(memory, "update_memory", new=AsyncMock(return_value=None)):
        response = client.patch(f"/memories/{TEST_MEMORY_ID}", json={"content": "new"})

    assert response.status_code == 404
    assert "not found" in response.json()["detail"].lower()


def test_delete_memory_returns_deleted_status():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(memory, "delete_memory", new=AsyncMock(return_value=True)) as mock_delete:
        response = client.delete(f"/memories/{TEST_MEMORY_ID}")

    assert response.status_code == 200
    assert response.json() == {"status": "deleted"}
    mock_delete.assert_awaited_once_with("auth0|user_test", TEST_MEMORY_ID)


def test_recall_memory_returns_lightweight_metadata():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    updated_at = datetime(2026, 1, 1, tzinfo=timezone.utc)

    with patch.object(
        memory,
        "recall_archival_entries",
        new=AsyncMock(
            return_value=[
                SimpleNamespace(
                    id=TEST_MEMORY_ID,
                    content="launch date is May 1",
                    score=1.25,
                    kind="archival",
                    scope="user",
                    agent_id=None,
                    updated_at=updated_at,
                )
            ]
        ),
    ) as mock_recall:
        response = client.post("/memories/recall", json={"query": "launch", "limit": 5})

    assert response.status_code == 200
    assert response.json() == [
        {
            "id": TEST_MEMORY_ID,
            "content": "launch date is May 1",
            "score": 1.25,
            "kind": "archival",
            "scope": "user",
            "agent_id": None,
            "updated_at": updated_at.isoformat(),
        }
    ]
    mock_recall.assert_awaited_once_with("auth0|user_test", "launch", agent_id=None, limit=5)


def test_recall_memory_rejects_oversized_query():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(memory, "recall_archival_entries", new=AsyncMock()) as mock_recall:
        response = client.post(
            "/memories/recall",
            json={"query": "x" * (memory.MAX_MEMORY_QUERY_CHARS + 1)},
        )

    assert response.status_code == 422
    mock_recall.assert_not_awaited()
