from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.endpoints import memory
from app.middleware.auth0_middleware import Auth0User

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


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
    return SimpleNamespace(
        id=f"{subject_type}-{block_type}",
        subject_type=subject_type,
        subject_id=subject_id,
        block_type=block_type,
        content=content,
        owner_user_id="auth0|user_test",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )


async def test_update_memory_block_endpoint_uses_cas_update_for_core(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_update = AsyncMock(return_value=_make_block("core", "- new fact"))
    monkeypatch.setattr(memory, "update_memory_block_with_expected", mock_update)

    response = await memory.update_memory_block_endpoint(
        request=memory.MemoryBlockUpdateRequest(
            content="- new fact",
            expected_updated_at="2026-01-01T00:00:00Z",
        ),
        block_type="core",
        scope="user",
        agent_id=None,
        current_user=_test_user(),
    )

    assert response.block_type == "core"
    mock_update.assert_awaited_once_with(
        "auth0|user_test",
        "- new fact",
        "core",
        expected_updated_at=datetime(2026, 1, 1),
        scope="user",
        agent_id=None,
    )


async def test_update_memory_block_endpoint_passes_agent_scope_to_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_update = AsyncMock(
        return_value=_make_block(
            "archival",
            "- archived fact",
            subject_type="agent",
            subject_id="auth0|user_test:agent-x",
        )
    )
    monkeypatch.setattr(memory, "update_memory_block_with_expected", mock_update)

    response = await memory.update_memory_block_endpoint(
        request=memory.MemoryBlockUpdateRequest(content="- archived fact"),
        block_type="archival",
        scope="agent",
        agent_id="agent-x",
        current_user=_test_user(),
    )

    assert response.block_type == "archival"
    assert response.scope == "agent"
    assert response.agent_id == "agent-x"
    mock_update.assert_awaited_once_with(
        "auth0|user_test",
        "- archived fact",
        "archival",
        expected_updated_at=None,
        scope="agent",
        agent_id="agent-x",
    )


async def test_delete_memory_block_endpoint_delegates_scope_to_service(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_delete = AsyncMock(return_value=True)
    monkeypatch.setattr(memory, "delete_memory_block", mock_delete)

    response = await memory.delete_memory_block_endpoint(
        block_type="core",
        scope="agent",
        agent_id="agent-x",
        current_user=_test_user(),
    )

    assert response.status == "deleted"
    mock_delete.assert_awaited_once_with("auth0|user_test", "core", scope="agent", agent_id="agent-x")
