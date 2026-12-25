from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core import conversation_access
from agentflow_core.conversations import access_control_service
from tests.fixtures.principals import canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory


async def test_conversation_exists_uses_the_dedicated_database_probe(monkeypatch) -> None:
    conversation_id = RealTestDataFactory.create_unique_id("conv")
    db = SimpleNamespace(conversation_exists=AsyncMock(return_value=True))
    get_database = AsyncMock(return_value=db)
    monkeypatch.setattr(conversation_access, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(conversation_access, "get_database", get_database)

    assert await conversation_access.conversation_exists(conversation_id) is True

    get_database.assert_awaited_once_with()
    db.conversation_exists.assert_awaited_once_with(conversation_id)


async def test_verify_conversation_access_requires_and_forwards_validated_identity(monkeypatch) -> None:
    conversation_id = RealTestDataFactory.create_unique_id("conv")
    user_id = canonical_test_user_id("conversation-access-editor")
    db = SimpleNamespace(verify_conversation_access=AsyncMock(return_value=True))
    get_database = AsyncMock(return_value=db)
    monkeypatch.setattr(conversation_access, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(conversation_access, "get_database", get_database)

    assert (
        await conversation_access.verify_conversation_access(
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


async def test_verify_conversation_access_rejects_missing_identity_before_database_lookup(monkeypatch) -> None:
    get_database = AsyncMock()
    monkeypatch.setattr(conversation_access, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(conversation_access, "get_database", get_database)

    with pytest.raises(ValueError, match="grantee_id is required"):
        await conversation_access.verify_conversation_access(
            RealTestDataFactory.create_unique_id("conv"),
            None,  # type: ignore[arg-type]
        )

    get_database.assert_not_awaited()


@pytest.mark.parametrize("guard", ["conversation", "attachment_upload"])
async def test_authorization_guards_raise_domain_denial_and_preserve_allowed_access(monkeypatch, guard):
    from agentflow_core.agent_chat_error_classifier import classify_agent_chat_error

    check = AsyncMock(return_value=False)
    db = SimpleNamespace(verify_conversation_access=check, verify_attachment_upload_access=check)
    monkeypatch.setattr(conversation_access, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(conversation_access, "get_database", AsyncMock(return_value=db))
    require = (
        access_control_service.require_conversation_access
        if guard == "conversation"
        else access_control_service.require_attachment_upload_access
    )
    actor = canonical_test_user_id("access-denial")
    with pytest.raises(access_control_service.ConversationAccessDenied, match="^Conversation not found$") as denied:
        await require("conv_unavailable", actor)
    assert classify_agent_chat_error(exc=denied.value) == {
        "error_source": "agentflow",
        "error_category": "not_found",
        "retryable": False,
    }
    assert denied.value.to_error_info().error_type == "ConversationAccessDenied"
    check.return_value = True
    assert await require("conv_available", actor) is None
