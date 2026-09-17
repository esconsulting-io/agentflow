from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from app.endpoints import attachment_access
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.database.base import ConversationPartData
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _user(
    *,
    user_id: str = canonical_test_user_id("auth0|owner"),
    principal_type: str = "user",
    scopes: list[str] | None = None,
) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=user_id,
        email="owner@example.com",
        tenant_name="syncly",
        principal_type=principal_type,  # type: ignore[arg-type]
        token_scopes=scopes or [],
    )


async def test_attachment_access_allows_uploading_user_without_conversation() -> None:
    await attachment_access.require_attachment_access(
        {"uploaded_by_user_id": canonical_test_user_id("auth0|owner")}, _user()
    )


async def test_attachment_access_rejects_unassigned_attachment_for_other_user() -> None:
    with pytest.raises(HTTPException) as exc_info:
        await attachment_access.require_attachment_access(
            {"uploaded_by_user_id": canonical_test_user_id("auth0|owner")},
            _user(user_id=canonical_test_user_id("auth0|x")),
        )

    assert exc_info.value.status_code == 404


@pytest.mark.parametrize("conversation_id", [None, "", 123, " conv-1 "])
async def test_attachment_access_uses_uploader_for_noncanonical_conversation_metadata(
    conversation_id: object,
) -> None:
    await attachment_access.require_attachment_access(
        {
            "conversation_id": conversation_id,
            "uploaded_by_user_id": canonical_test_user_id("auth0|owner"),
        },
        _user(),
    )


async def test_attachment_access_does_not_use_immutable_metadata_conversation() -> None:
    with pytest.raises(HTTPException) as exc_info:
        await attachment_access.require_attachment_access(
            {
                "conversation_id": None,
                "metadata": {"conversation_id": "conv-1", "uploaded_by_user_id": canonical_test_user_id("auth0|owner")},
            },
            _user(user_id=canonical_test_user_id("auth0|x")),
        )

    assert exc_info.value.status_code == 404


async def test_attachment_access_delegates_linked_conversation_access(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    async def _require_conversation_access(conversation_id: str, user_id: str) -> None:
        calls.append((conversation_id, user_id))

    monkeypatch.setattr(attachment_access, "require_conversation_access", _require_conversation_access)

    await attachment_access.require_attachment_access({"conversation_id": "conv-1"}, _user())

    assert calls == [("conv-1", canonical_test_user_id("auth0|owner"))]


async def test_gather_authorized_attachment_metadata_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    active = 0
    max_active = 0

    async def _get_authorized_attachment_metadata(file_id: str, current_user: AuthenticatedPrincipal) -> dict:  # noqa: ARG001
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0)
        active -= 1
        return {"file_id": file_id}

    monkeypatch.setattr(attachment_access, "DEFAULT_CONCURRENCY_LIMIT", 2)
    monkeypatch.setattr(
        attachment_access,
        "get_authorized_attachment_metadata",
        _get_authorized_attachment_metadata,
    )

    metadata_by_file_id = await attachment_access.gather_authorized_attachment_metadata_by_file_id(
        ["file-1", "file-2", "file-3", "file-4"],
        _user(),
    )

    assert max_active == 2
    assert metadata_by_file_id == {
        "file-1": {"file_id": "file-1"},
        "file-2": {"file_id": "file-2"},
        "file-3": {"file_id": "file-3"},
        "file-4": {"file_id": "file-4"},
    }


async def test_attachment_access_allows_scoped_machine_admin_without_conversation() -> None:
    await attachment_access.require_attachment_access(
        {"uploaded_by_user_id": canonical_test_user_id("auth0|owner")},
        _user(user_id="machine-client", principal_type="machine", scopes=["agentflow:admin"]),
    )


async def test_attachment_access_rejects_unscoped_machine_principal_without_conversation() -> None:
    with pytest.raises(HTTPException) as exc_info:
        await attachment_access.require_attachment_access(
            {"uploaded_by_user_id": canonical_test_user_id("auth0|owner")},
            _user(user_id="machine-client", principal_type="machine", scopes=["agentflow:conversations"]),
        )

    assert exc_info.value.status_code == 404


async def test_attachment_access_uses_visible_message_reference_when_source_conversation_is_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    file_id = RealTestDataFactory.create_uuid()
    source_conversation_id = RealTestDataFactory.create_unique_id("source-conversation")
    destination_conversation_id = RealTestDataFactory.create_unique_id("destination-conversation")
    message_id = RealTestDataFactory.create_unique_id("destination-message")
    viewer_id = canonical_test_user_id(f"auth0|{RealTestDataFactory.create_unique_id('destination-viewer')}")
    metadata = {"file_id": file_id, "conversation_id": source_conversation_id}
    destination_part = ConversationPartData(
        id=message_id,
        conversation_id=destination_conversation_id,
        part_type="user",
        seq=1,
        enrichment_data={"attachments": [{"file_id": file_id}]},
        extra_metadata={"attachment_reference_ids": [file_id]},
    )
    destination_access_calls: list[tuple[str, str]] = []

    async def _deny_source_access(_metadata: dict, _current_user: AuthenticatedPrincipal) -> None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    async def _require_destination_access(conversation_id: str, user_id: str) -> None:
        destination_access_calls.append((conversation_id, user_id))

    monkeypatch.setattr(
        attachment_access,
        "get_attachment_metadata",
        AsyncMock(return_value=metadata),
    )
    monkeypatch.setattr(attachment_access, "require_attachment_access", _deny_source_access)
    monkeypatch.setattr(
        attachment_access.ConversationService,
        "get_conversation_part",
        AsyncMock(return_value=destination_part),
    )
    monkeypatch.setattr(attachment_access, "require_conversation_access", _require_destination_access)

    result = await attachment_access.get_authorized_attachment_metadata(
        file_id,
        _user(user_id=viewer_id),
        reference_message_id=message_id,
    )

    assert result == metadata
    assert destination_access_calls == [(destination_conversation_id, viewer_id)]


async def test_attachment_access_rejects_client_forged_reference_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    file_id = RealTestDataFactory.create_uuid()
    source_conversation_id = RealTestDataFactory.create_unique_id("source-conversation")
    destination_conversation_id = RealTestDataFactory.create_unique_id("destination-conversation")
    message_id = RealTestDataFactory.create_unique_id("forged-message")
    metadata = {"file_id": file_id, "conversation_id": source_conversation_id}
    forged_part = ConversationPartData(
        id=message_id,
        conversation_id=destination_conversation_id,
        part_type="user",
        seq=1,
        extra_metadata={"attachment_reference_ids": [file_id]},
    )

    async def _deny_source_access(_metadata: dict, _current_user: AuthenticatedPrincipal) -> None:
        raise HTTPException(status_code=404, detail="Conversation not found")

    monkeypatch.setattr(
        attachment_access,
        "get_attachment_metadata",
        AsyncMock(return_value=metadata),
    )
    monkeypatch.setattr(attachment_access, "require_attachment_access", _deny_source_access)
    monkeypatch.setattr(
        attachment_access.ConversationService,
        "get_conversation_part",
        AsyncMock(return_value=forged_part),
    )

    with pytest.raises(HTTPException) as exc_info:
        await attachment_access.get_authorized_attachment_metadata(
            file_id,
            _user(
                user_id=canonical_test_user_id(f"auth0|{RealTestDataFactory.create_unique_id('destination-viewer')}")
            ),
            reference_message_id=message_id,
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Attachment not found"


async def test_attachment_access_hides_valid_reference_when_destination_is_inaccessible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    file_id = RealTestDataFactory.create_uuid()
    source_conversation_id = RealTestDataFactory.create_unique_id("source-conversation")
    destination_conversation_id = RealTestDataFactory.create_unique_id("destination-conversation")
    message_id = RealTestDataFactory.create_unique_id("destination-message")
    destination_part = ConversationPartData(
        id=message_id,
        conversation_id=destination_conversation_id,
        part_type="user",
        seq=1,
        enrichment_data={"attachments": [{"file_id": file_id}]},
        extra_metadata={"attachment_reference_ids": [file_id]},
    )

    async def _deny_access(*_args: object) -> None:
        raise HTTPException(status_code=403, detail="Forbidden")

    monkeypatch.setattr(
        attachment_access,
        "get_attachment_metadata",
        AsyncMock(return_value={"file_id": file_id, "conversation_id": source_conversation_id}),
    )
    monkeypatch.setattr(attachment_access, "require_attachment_access", _deny_access)
    monkeypatch.setattr(
        attachment_access.ConversationService,
        "get_conversation_part",
        AsyncMock(return_value=destination_part),
    )
    monkeypatch.setattr(attachment_access, "require_conversation_access", _deny_access)

    with pytest.raises(HTTPException) as exc_info:
        await attachment_access.get_authorized_attachment_metadata(
            file_id,
            _user(
                user_id=canonical_test_user_id(f"auth0|{RealTestDataFactory.create_unique_id('unauthorized-viewer')}")
            ),
            reference_message_id=message_id,
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Attachment not found"


@pytest.mark.parametrize("message_id", ["", " padded-message "])
async def test_attachment_access_rejects_malformed_reference_message_id_before_lookup(
    monkeypatch: pytest.MonkeyPatch,
    message_id: str,
) -> None:
    metadata_lookup = AsyncMock()
    monkeypatch.setattr(attachment_access, "get_attachment_metadata", metadata_lookup)

    with pytest.raises(HTTPException) as exc_info:
        await attachment_access.get_authorized_attachment_metadata(
            RealTestDataFactory.create_uuid(),
            _user(),
            reference_message_id=message_id,
        )

    assert exc_info.value.status_code == 400
    metadata_lookup.assert_not_awaited()
