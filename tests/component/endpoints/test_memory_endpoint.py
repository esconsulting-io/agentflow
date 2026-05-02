"""Tests for the /memory endpoint surface.

Covers list, get, put, and delete on the memory-block CRUD paths. Service-layer
behavior (CAS, size validation, prompt cache invalidation) is covered by
``tests/unit/framework/test_memory_service*.py`` — these tests only exercise
the HTTP surface.
"""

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


def _make_block(
    block_type: str = "core",
    content: str = "- likes Python",
    *,
    subject_type: str = "user",
    subject_id: str = "auth0|user_test",
) -> SimpleNamespace:
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        id=f"{subject_type}-{block_type}",
        subject_type=subject_type,
        subject_id=subject_id,
        block_type=block_type,
        content=content,
        owner_user_id="auth0|user_test",
        created_at=now,
        updated_at=now,
    )


def test_list_memory_blocks_returns_empty_list_for_new_user():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    with patch.object(memory, "list_memory_blocks_service", new=AsyncMock(return_value=[])) as mock_list:
        response = client.get("/memory/blocks")

    assert response.status_code == 200
    assert response.json() == []
    mock_list.assert_awaited_once_with("auth0|user_test", scope="user", agent_id=None)


def test_list_memory_blocks_returns_core_and_archival():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    with patch.object(
        memory,
        "list_memory_blocks_service",
        new=AsyncMock(return_value=[_make_block("core", "- core fact"), _make_block("archival", "- archival fact")]),
    ):
        response = client.get("/memory/blocks")

    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 2
    assert {b["block_type"] for b in payload} == {"core", "archival"}
    assert {b["scope"] for b in payload} == {"user"}


def test_get_memory_block_404_for_missing_block():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(memory, "get_memory_block", new=AsyncMock(return_value=None)):
        response = client.get("/memory/blocks/core")

    assert response.status_code == 404
    assert "not found" in response.json()["detail"].lower()


def test_get_memory_block_returns_content():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    block = _make_block("core", "- remembered fact")

    with patch.object(memory, "get_memory_block", new=AsyncMock(return_value=block)):
        response = client.get("/memory/blocks/core")

    assert response.status_code == 200
    payload = response.json()
    assert payload["block_type"] == "core"
    assert payload["content"] == "- remembered fact"
    assert payload["scope"] == "user"
    assert "updated_at" in payload


def test_get_agent_memory_block_returns_agent_scope_metadata():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    block = _make_block(
        "core",
        "- agent fact",
        subject_type="agent",
        subject_id="auth0|user_test:agent-x",
    )

    with patch.object(memory, "get_memory_block", new=AsyncMock(return_value=block)) as mock_get:
        response = client.get("/memory/blocks/core?scope=agent&agent_id=agent-x")

    assert response.status_code == 200
    payload = response.json()
    assert payload["scope"] == "agent"
    assert payload["agent_id"] == "agent-x"
    mock_get.assert_awaited_once_with("auth0|user_test", "core", scope="agent", agent_id="agent-x")


def test_put_memory_block_delegates_expected_updated_at_to_service():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    block = _make_block("core", "- new fact")
    expected_at = datetime(2026, 1, 1, tzinfo=timezone.utc)

    with patch.object(memory, "update_memory_block_with_expected", new=AsyncMock(return_value=block)) as mock_update:
        response = client.put(
            "/memory/blocks/core",
            json={"content": "- new fact", "expected_updated_at": expected_at.isoformat()},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["content"] == "- new fact"
    mock_update.assert_awaited_once_with(
        "auth0|user_test",
        "- new fact",
        "core",
        expected_updated_at=datetime(2026, 1, 1),
        scope="user",
        agent_id=None,
    )


def test_put_memory_block_returns_409_on_cas_conflict():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(
        memory,
        "update_memory_block_with_expected",
        new=AsyncMock(side_effect=memory.MemoryBlockConflict("memory block was modified concurrently")),
    ):
        response = client.put("/memory/blocks/core", json={"content": "- stale write"})

    assert response.status_code == 409
    assert "modified concurrently" in response.json()["detail"]


def test_delete_memory_block_delegates_scope_to_service():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(memory, "delete_memory_block", new=AsyncMock(return_value=True)) as mock_delete:
        response = client.delete("/memory/blocks/core?scope=agent&agent_id=agent-x")

    assert response.status_code == 200
    assert response.json() == {"status": "deleted"}
    mock_delete.assert_awaited_once_with("auth0|user_test", "core", scope="agent", agent_id="agent-x")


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
                    content="- launch date is May 1",
                    score=1.25,
                    block_type="archival",
                    scope="user",
                    agent_id=None,
                    line_number=3,
                    updated_at=updated_at,
                )
            ]
        ),
    ) as mock_recall:
        response = client.post("/memory/recall", json={"query": "launch", "limit": 5})

    assert response.status_code == 200
    assert response.json() == [
        {
            "content": "- launch date is May 1",
            "score": 1.25,
            "block_type": "archival",
            "scope": "user",
            "agent_id": None,
            "line_number": 3,
            "updated_at": updated_at.isoformat(),
        }
    ]
    mock_recall.assert_awaited_once_with("auth0|user_test", "launch", agent_id=None, limit=5)
