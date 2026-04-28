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


def _make_block(block_type: str = "core", content: str = "- likes Python") -> SimpleNamespace:
    return SimpleNamespace(
        block_type=block_type,
        content=content,
        updated_at=datetime.now(timezone.utc),
    )


async def test_update_memory_block_endpoint_invalidates_core_prompt_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    invalidations: list[dict[str, str]] = []
    monkeypatch.setattr(memory, "update_memory_block", AsyncMock(return_value=_make_block("core", "- new fact")))
    monkeypatch.setattr(
        memory,
        "invalidate_user_prompt_block_cache",
        lambda **kwargs: invalidations.append(kwargs),
    )

    response = await memory.update_memory_block_endpoint(
        request=memory.MemoryBlockUpdateRequest(content="- new fact"),
        block_type="core",
        current_user=_test_user(),
    )

    assert response.block_type == "core"
    assert invalidations == [{"tenant_id": "tenant-a", "user_id": "auth0|user_test"}]


async def test_update_memory_block_endpoint_skips_archival_prompt_cache_invalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invalidations: list[dict[str, str]] = []
    monkeypatch.setattr(
        memory,
        "update_memory_block",
        AsyncMock(return_value=_make_block("archival", "- archived fact")),
    )
    monkeypatch.setattr(
        memory,
        "invalidate_user_prompt_block_cache",
        lambda **kwargs: invalidations.append(kwargs),
    )

    response = await memory.update_memory_block_endpoint(
        request=memory.MemoryBlockUpdateRequest(content="- archived fact"),
        block_type="archival",
        current_user=_test_user(),
    )

    assert response.block_type == "archival"
    assert invalidations == []


async def test_delete_memory_block_endpoint_invalidates_core_prompt_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    invalidations: list[dict[str, str]] = []
    monkeypatch.setattr(memory, "delete_memory_block", AsyncMock(return_value=True))
    monkeypatch.setattr(
        memory,
        "invalidate_user_prompt_block_cache",
        lambda **kwargs: invalidations.append(kwargs),
    )

    response = await memory.delete_memory_block_endpoint(block_type="core", current_user=_test_user())

    assert response == {"status": "deleted"}
    assert invalidations == [{"tenant_id": "tenant-a", "user_id": "auth0|user_test"}]
