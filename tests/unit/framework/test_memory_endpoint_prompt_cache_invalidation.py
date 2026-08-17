from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.endpoints import memory
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.database.base import MemoryData
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

TEST_MEMORY_ID = "00000000-0000-4000-8000-000000000001"


def _test_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_test"),
        email="test@example.com",
        tenant_name="tenant-a",
        name="Test User",
    )


def _make_memory(kind: Literal["core", "archival"] = "core", content: str = "likes Python") -> MemoryData:
    return MemoryData(
        id=TEST_MEMORY_ID,
        kind=kind,
        content=content,
        scope="user",
        agent_id=None,
        owner_user_id=canonical_test_user_id("auth0|user_test"),
        source_conversation_id=None,
        valid_until=None,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        deleted_at=None,
    )


async def test_create_memory_endpoint_delegates_to_service(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_create = AsyncMock(return_value=_make_memory("core", "new fact"))
    monkeypatch.setattr(memory, "create_memory", mock_create)

    response = await memory.create_memory_endpoint(
        request=memory.MemoryCreateRequest(content="new fact", kind="core"),
        current_user=_test_user(),
    )

    assert response.kind == "core"
    mock_create.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        "new fact",
        "core",
        scope="user",
        agent_id=None,
        valid_until=None,
    )


async def test_update_memory_endpoint_delegates_to_service(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_update = AsyncMock(return_value=_make_memory("archival", "updated fact"))
    monkeypatch.setattr(memory, "update_memory", mock_update)

    response = await memory.update_memory_endpoint(
        request=memory.MemoryUpdateRequest(content="updated fact", kind="archival"),
        memory_id=UUID(TEST_MEMORY_ID),
        current_user=_test_user(),
    )

    assert response.kind == "archival"
    mock_update.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        TEST_MEMORY_ID,
        content="updated fact",
        kind="archival",
        valid_until=None,
        set_valid_until=False,
    )


async def test_update_memory_endpoint_clears_expiry_on_explicit_null(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_update = AsyncMock(return_value=_make_memory("archival", "updated fact"))
    monkeypatch.setattr(memory, "update_memory", mock_update)

    await memory.update_memory_endpoint(
        request=memory.MemoryUpdateRequest(valid_until=None),
        memory_id=UUID(TEST_MEMORY_ID),
        current_user=_test_user(),
    )

    mock_update.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        TEST_MEMORY_ID,
        content=None,
        kind=None,
        valid_until=None,
        set_valid_until=True,
    )


async def test_delete_memory_endpoint_delegates_to_service(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_delete = AsyncMock(return_value=True)
    monkeypatch.setattr(memory, "delete_memory", mock_delete)

    response = await memory.delete_memory_endpoint(
        memory_id=UUID(TEST_MEMORY_ID),
        current_user=_test_user(),
    )

    assert response.status == "deleted"
    mock_delete.assert_awaited_once_with(canonical_test_user_id("auth0|user_test"), TEST_MEMORY_ID)
