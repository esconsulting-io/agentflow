from __future__ import annotations

import asyncio

from fastapi import HTTPException
import pytest

from app.endpoints import attachment_access
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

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


async def test_attachment_filter_drops_invisible_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _require_conversation_access(conversation_id: str, user_id: str) -> None:  # noqa: ARG001
        if conversation_id == "conv-denied":
            raise HTTPException(status_code=404, detail="Conversation not found")

    monkeypatch.setattr(attachment_access, "require_conversation_access", _require_conversation_access)

    visible = await attachment_access.filter_authorized_attachments(
        [
            {"file_id": "a", "conversation_id": "conv-ok"},
            {"file_id": "b", "conversation_id": "conv-denied"},
            {"file_id": "c", "uploaded_by_user_id": canonical_test_user_id("auth0|owner")},
        ],
        _user(),
    )

    assert [row["file_id"] for row in visible] == ["a", "c"]
