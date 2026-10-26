from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import framework.services.access_control_service as access_control_service
from tests.fixtures.principals import canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory


@pytest.mark.asyncio
async def test_conversation_exists_uses_the_dedicated_database_probe(monkeypatch) -> None:
    conversation_id = RealTestDataFactory.create_unique_id("conv")
    db = SimpleNamespace(conversation_exists=AsyncMock(return_value=True))
    get_database = AsyncMock(return_value=db)
    monkeypatch.setattr(access_control_service, "get_database", get_database)

    assert await access_control_service.conversation_exists(conversation_id) is True

    get_database.assert_awaited_once_with()
    db.conversation_exists.assert_awaited_once_with(conversation_id)


@pytest.mark.asyncio
async def test_verify_conversation_access_requires_and_forwards_validated_identity(monkeypatch) -> None:
    conversation_id = RealTestDataFactory.create_unique_id("conv")
    user_id = canonical_test_user_id("conversation-access-editor")
    db = SimpleNamespace(verify_conversation_access=AsyncMock(return_value=True))
    get_database = AsyncMock(return_value=db)
    monkeypatch.setattr(access_control_service, "get_database", get_database)

    assert (
        await access_control_service.verify_conversation_access(
            conversation_id,
            user_id,
            required_access_level="editor",
        )
        is True
    )

    get_database.assert_awaited_once_with()
    db.verify_conversation_access.assert_awaited_once_with(
        conversation_id,
        user_id,
        required_access_level="editor",
        scope_partition_key=None,
        session=None,
    )


@pytest.mark.asyncio
async def test_verify_conversation_access_rejects_missing_identity_before_database_lookup(monkeypatch) -> None:
    get_database = AsyncMock()
    monkeypatch.setattr(access_control_service, "get_database", get_database)

    with pytest.raises(ValueError, match="grantee_id is required"):
        await access_control_service.verify_conversation_access(
            RealTestDataFactory.create_unique_id("conv"),
            None,  # type: ignore[arg-type]
        )

    get_database.assert_not_awaited()
