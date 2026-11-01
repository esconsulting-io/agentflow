"""Tests for the /memories endpoint surface."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import memory
from app.endpoints.personal_scope import PersonalResourceContext
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.database.base import MemoryCreateResult, MemoryData
from framework.memory.memory_service import MemoryScopePartition
from framework.models.memory_policy import MemoryPolicy
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.core, pytest.mark.unit]

TEST_MEMORY_ID = "00000000-0000-4000-8000-000000000001"
TEST_SCOPE_PARTITION = "scope:v1:test-memory-endpoint"
TEST_PARTITION = MemoryScopePartition(TEST_SCOPE_PARTITION)


def _build_test_app(current_user_dependency):
    app = FastAPI()
    app.include_router(memory.router)

    async def personal_context_dependency() -> PersonalResourceContext:
        return PersonalResourceContext(
            principal=current_user_dependency(),
            scope_partition_key=TEST_SCOPE_PARTITION,
        )

    app.dependency_overrides[memory.get_personal_resource_context] = personal_context_dependency
    return app


def _test_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_test"),
        email="test@example.com",
        tenant_name="tenant-a",
        name="Test User",
    )


def _make_memory(
    kind: Literal["core", "archival"] = "core",
    content: str = "likes Python",
    *,
    scope: str = "user",
    agent_id: str | None = None,
    source_conversation_id: str | None = None,
    valid_until: datetime | None = None,
) -> MemoryData:
    now = datetime.now(timezone.utc)
    return MemoryData(
        id=TEST_MEMORY_ID,
        kind=kind,
        content=content,
        scope=scope,
        agent_id=agent_id,
        owner_user_id=canonical_test_user_id("auth0|user_test"),
        source_conversation_id=source_conversation_id,
        valid_until=valid_until,
        created_at=now,
        updated_at=now,
    )


def test_list_memories_returns_empty_list_for_new_user():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    with (
        patch.object(memory, "list_memories_service", new=AsyncMock(return_value=[])) as mock_list,
        patch.object(memory, "count_memories_service", new=AsyncMock(return_value=0)) as mock_count,
    ):
        response = client.get("/memories")

    assert response.status_code == 200
    assert response.json() == {"memories": [], "total": 0, "limit": 50, "offset": 0}
    mock_list.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        scope="user",
        agent_id=None,
        kind=None,
        limit=50,
        offset=0,
        partition=TEST_PARTITION,
    )
    mock_count.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"), scope="user", agent_id=None, kind=None, partition=TEST_PARTITION
    )


def test_list_memories_returns_core_and_archival_rows():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    rows = [_make_memory("core", "core fact"), _make_memory("archival", "archival fact")]
    with (
        patch.object(memory, "list_memories_service", new=AsyncMock(return_value=rows)) as mock_list,
        patch.object(memory, "count_memories_service", new=AsyncMock(return_value=2)) as mock_count,
    ):
        response = client.get("/memories")

    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 2
    assert payload["limit"] == 50
    assert payload["offset"] == 0
    assert {item["kind"] for item in payload["memories"]} == {"core", "archival"}
    assert {item["scope"] for item in payload["memories"]} == {"user"}
    mock_list.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        scope="user",
        agent_id=None,
        kind=None,
        limit=50,
        offset=0,
        partition=TEST_PARTITION,
    )
    mock_count.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"), scope="user", agent_id=None, kind=None, partition=TEST_PARTITION
    )


def test_list_memories_applies_spa_all_scope_pagination_filters():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    rows = [_make_memory("archival", "agent fact", scope="agent", agent_id="ResearchAgent")]
    with (
        patch.object(memory, "list_memories_service", new=AsyncMock(return_value=rows)) as mock_list,
        patch.object(memory, "count_memories_service", new=AsyncMock(return_value=201)) as mock_count,
    ):
        response = client.get("/memories?scope=all&kind=archival&limit=200&offset=200")

    assert response.status_code == 200
    assert response.json() == {
        "memories": [
            {
                "id": TEST_MEMORY_ID,
                "kind": "archival",
                "content": "agent fact",
                "scope": "agent",
                "agent_id": "ResearchAgent",
                "source_conversation_id": None,
                "valid_until": None,
                "created_at": rows[0].created_at.isoformat(),
                "updated_at": rows[0].updated_at.isoformat(),
            }
        ],
        "total": 201,
        "limit": 200,
        "offset": 200,
    }
    mock_list.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        scope="all",
        agent_id=None,
        kind="archival",
        limit=200,
        offset=200,
        partition=TEST_PARTITION,
    )
    mock_count.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        scope="all",
        agent_id=None,
        kind="archival",
        partition=TEST_PARTITION,
    )


def test_create_memory_delegates_to_service():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    new_memory = _make_memory("core", "new fact")

    with patch.object(
        memory,
        "create_memory",
        new=AsyncMock(return_value=MemoryCreateResult(memory=new_memory, outcome="created")),
    ) as mock_create:
        response = client.post("/memories", json={"kind": "core", "content": "new fact"})

    assert response.status_code == 201
    assert response.json()["content"] == "new fact"
    assert response.json()["kind"] == "core"
    mock_create.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        "new fact",
        "core",
        scope="user",
        agent_id=None,
        valid_until=None,
        partition=TEST_PARTITION,
    )


def test_create_agent_memory_delegates_scope_to_service():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    new_memory = _make_memory("archival", "agent fact", scope="agent", agent_id="agent-x")

    with patch.object(
        memory,
        "create_memory",
        new=AsyncMock(return_value=MemoryCreateResult(memory=new_memory, outcome="created")),
    ) as mock_create:
        response = client.post(
            "/memories",
            json={"kind": "archival", "content": "agent fact", "scope": "agent", "agent_id": "agent-x"},
        )

    assert response.status_code == 201
    assert response.json()["scope"] == "agent"
    assert response.json()["agent_id"] == "agent-x"
    mock_create.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        "agent fact",
        "archival",
        scope="agent",
        agent_id="agent-x",
        valid_until=None,
        partition=TEST_PARTITION,
    )


def test_create_archival_memory_preserves_instant_and_returns_utc_offset():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    new_memory = _make_memory(
        "archival",
        "temporary fact",
        valid_until=datetime(2026, 8, 1, 16),
    )

    with patch.object(
        memory,
        "create_memory",
        new=AsyncMock(return_value=MemoryCreateResult(memory=new_memory, outcome="created")),
    ) as mock_create:
        response = client.post(
            "/memories",
            json={
                "kind": "archival",
                "content": "temporary fact",
                "valid_until": "2026-08-01T12:00:00-04:00",
            },
        )

    assert response.status_code == 201
    assert response.json()["valid_until"] == "2026-08-01T16:00:00+00:00"
    mock_create.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        "temporary fact",
        "archival",
        scope="user",
        agent_id=None,
        valid_until=datetime.fromisoformat("2026-08-01T12:00:00-04:00"),
        partition=TEST_PARTITION,
    )


def test_create_archival_memory_rejects_naive_valid_until():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(memory, "create_memory", new=AsyncMock()) as mock_create:
        response = client.post(
            "/memories",
            json={
                "kind": "archival",
                "content": "temporary fact",
                "valid_until": "2026-08-01T12:00:00",
            },
        )

    assert response.status_code == 422
    mock_create.assert_not_awaited()


def test_patch_memory_updates_existing_row():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    updated = _make_memory("archival", "updated fact")

    with patch.object(memory, "update_memory", new=AsyncMock(return_value=updated)) as mock_update:
        response = client.patch(
            f"/memories/{TEST_MEMORY_ID}",
            json={"expected_updated_at": "2026-01-01T00:00:00", "kind": "archival", "content": "updated fact"},
        )

    assert response.status_code == 200
    assert response.json()["kind"] == "archival"
    mock_update.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        TEST_MEMORY_ID,
        expected_updated_at=datetime(2026, 1, 1),
        content="updated fact",
        kind="archival",
        valid_until=None,
        set_valid_until=False,
        partition=TEST_PARTITION,
    )


def test_patch_memory_sets_valid_until():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    valid_until = datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)
    updated = _make_memory("archival", "temporary fact", valid_until=valid_until)

    with patch.object(memory, "update_memory", new=AsyncMock(return_value=updated)) as mock_update:
        response = client.patch(
            f"/memories/{TEST_MEMORY_ID}",
            json={"expected_updated_at": "2026-01-01T00:00:00", "valid_until": valid_until.isoformat()},
        )

    assert response.status_code == 200
    assert response.json()["valid_until"] == valid_until.isoformat()
    mock_update.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        TEST_MEMORY_ID,
        expected_updated_at=datetime(2026, 1, 1),
        content=None,
        kind=None,
        valid_until=valid_until,
        set_valid_until=True,
        partition=TEST_PARTITION,
    )


def test_patch_memory_clears_valid_until():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    updated = _make_memory("archival", "temporary fact", valid_until=None)

    with patch.object(memory, "update_memory", new=AsyncMock(return_value=updated)) as mock_update:
        response = client.patch(
            f"/memories/{TEST_MEMORY_ID}", json={"expected_updated_at": "2026-01-01T00:00:00", "valid_until": None}
        )

    assert response.status_code == 200
    assert response.json()["valid_until"] is None
    mock_update.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        TEST_MEMORY_ID,
        expected_updated_at=datetime(2026, 1, 1),
        content=None,
        kind=None,
        valid_until=None,
        set_valid_until=True,
        partition=TEST_PARTITION,
    )


def test_patch_memory_returns_404_for_missing_row():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(memory, "update_memory", new=AsyncMock(return_value=None)):
        response = client.patch(
            f"/memories/{TEST_MEMORY_ID}", json={"expected_updated_at": "2026-01-01T00:00:00", "content": "new"}
        )

    assert response.status_code == 404
    assert "not found" in response.json()["detail"].lower()


def test_delete_memory_returns_deleted_status():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(memory, "delete_memory", new=AsyncMock(return_value=True)) as mock_delete:
        response = client.delete(f"/memories/{TEST_MEMORY_ID}")

    assert response.status_code == 200
    assert response.json() == {"status": "deleted"}
    mock_delete.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"), TEST_MEMORY_ID, partition=TEST_PARTITION
    )


def test_recall_memory_returns_lightweight_metadata():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    updated_at = datetime(2026, 1, 1, tzinfo=timezone.utc)

    with patch.object(
        memory,
        "recall_archival_matches",
        new=AsyncMock(
            return_value=SimpleNamespace(
                matches=[
                    SimpleNamespace(
                        id=TEST_MEMORY_ID,
                        content="launch date is May 1",
                        score=1.25,
                        kind="archival",
                        scope="user",
                        agent_id=None,
                        source_conversation_id="conv-source",
                        valid_until=None,
                        updated_at=updated_at,
                    )
                ],
                search="hybrid",
            )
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
            "source_conversation_id": "conv-source",
            "valid_until": None,
            "updated_at": updated_at.isoformat(),
        }
    ]
    mock_recall.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        "launch",
        agent_id=None,
        limit=5,
        min_score=MemoryPolicy().min_score,
        partition=TEST_PARTITION,
    )


def test_recall_memory_rejects_oversized_query():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    with patch.object(memory, "recall_archival_matches", new=AsyncMock()) as mock_recall:
        response = client.post(
            "/memories/recall",
            json={"query": "x" * (memory.MAX_MEMORY_QUERY_CHARS + 1)},
        )

    assert response.status_code == 422
    mock_recall.assert_not_awaited()


def test_patch_memory_requires_a_read_version_and_reports_conflict_without_success():
    from framework.database.base import MemoryContentConflict

    client = TestClient(_build_test_app(_test_user))
    with patch.object(
        memory, "update_memory", new=AsyncMock(side_effect=MemoryContentConflict("Memory changed."))
    ) as save:
        missing = client.patch(f"/memories/{TEST_MEMORY_ID}", json={"content": "new"})
        assert missing.status_code == 422
        save.assert_not_awaited()
        stale = client.patch(
            f"/memories/{TEST_MEMORY_ID}",
            json={
                "content": "new",
                "expected_updated_at": "2026-01-01T00:00:00",
            },
        )
        assert stale.status_code == 409
        assert stale.json() == {"detail": "Memory changed."}
