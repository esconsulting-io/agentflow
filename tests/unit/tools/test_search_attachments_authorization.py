from fastapi import HTTPException
import pytest

from framework.context.tool_context import clear_context, set_full_context
from tools.basic import file_operations

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _attachment_row(
    *,
    file_id: str,
    original_name: str,
    conversation_id: str | None,
    uploaded_by_user_id: str,
    estimated_tokens: int | None = 10,
) -> dict:
    return {
        "file_id": file_id,
        "original_name": original_name,
        "file_type": ".pdf",
        "file_size": 2048,
        "conversation_id": conversation_id,
        "uploaded_at": "2026-05-03T12:00:00+00:00",
        "uploaded_by_user_id": uploaded_by_user_id,
        "estimated_tokens": estimated_tokens,
        "summary": f"Summary for {original_name}",
    }


async def test_search_attachments_filters_conversation_and_unlinked_results(monkeypatch):
    rows = [
        _attachment_row(
            file_id="file_allowed_conv",
            original_name="allowed-conversation.pdf",
            conversation_id="conv-ok",
            uploaded_by_user_id="auth0|other",
        ),
        _attachment_row(
            file_id="file_allowed_conv_2",
            original_name="allowed-conversation-2.pdf",
            conversation_id="conv-ok",
            uploaded_by_user_id="auth0|other",
        ),
        _attachment_row(
            file_id="file_denied_conv",
            original_name="denied-conversation.pdf",
            conversation_id="conv-denied",
            uploaded_by_user_id="auth0|other",
        ),
        _attachment_row(
            file_id="file_owner_unlinked",
            original_name="owner-unlinked.pdf",
            conversation_id=None,
            uploaded_by_user_id="auth0|owner",
            estimated_tokens=None,
        ),
        _attachment_row(
            file_id="file_other_unlinked",
            original_name="other-unlinked.pdf",
            conversation_id=None,
            uploaded_by_user_id="auth0|other",
        ),
    ]

    async def _search_attachment_files(**_kwargs):
        return rows

    access_calls: list[str] = []

    async def _require_conversation_access(conversation_id: str, user_id: str):
        assert user_id == "auth0|owner"
        access_calls.append(conversation_id)
        if conversation_id == "conv-denied":
            raise HTTPException(status_code=404, detail="not found")

    monkeypatch.setattr(file_operations, "search_attachment_files", _search_attachment_files)
    monkeypatch.setattr(file_operations, "require_conversation_access", _require_conversation_access)
    clear_context()
    set_full_context(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id="auth0|owner",
        is_tenant_admin=False,
    )

    try:
        output = await file_operations.search_attachments(limit=10)
    finally:
        clear_context()

    assert "allowed-conversation.pdf" in output
    assert "allowed-conversation-2.pdf" in output
    assert "owner-unlinked.pdf" in output
    assert "unknown tokens" in output
    assert "denied-conversation.pdf" not in output
    assert "other-unlinked.pdf" not in output
    assert access_calls == ["conv-ok", "conv-denied"]


async def test_search_attachments_tenant_admin_can_see_all_results_without_row_access_checks(monkeypatch):
    rows = [
        _attachment_row(
            file_id="file_denied_conv",
            original_name="denied-conversation.pdf",
            conversation_id="conv-denied",
            uploaded_by_user_id="auth0|other",
        ),
        _attachment_row(
            file_id="file_other_unlinked",
            original_name="other-unlinked.pdf",
            conversation_id=None,
            uploaded_by_user_id="auth0|other",
        ),
    ]

    async def _search_attachment_files(**_kwargs):
        return rows

    async def _require_conversation_access(_conversation_id: str, _user_id: str):
        raise AssertionError("tenant admin path should not run per-conversation checks")

    monkeypatch.setattr(file_operations, "search_attachment_files", _search_attachment_files)
    monkeypatch.setattr(file_operations, "require_conversation_access", _require_conversation_access)
    clear_context()
    set_full_context(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id="auth0|admin",
        is_tenant_admin=True,
    )

    try:
        output = await file_operations.search_attachments(limit=10)
    finally:
        clear_context()

    assert "denied-conversation.pdf" in output
    assert "other-unlinked.pdf" in output
