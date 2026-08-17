from fastapi import HTTPException
import pytest

from framework.context.tool_context import clear_context, set_conversation_id
from framework.exceptions import ToolError
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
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
            uploaded_by_user_id=canonical_test_user_id("auth0|other"),
        ),
        _attachment_row(
            file_id="file_allowed_conv_2",
            original_name="allowed-conversation-2.pdf",
            conversation_id="conv-ok",
            uploaded_by_user_id=canonical_test_user_id("auth0|other"),
        ),
        _attachment_row(
            file_id="file_denied_conv",
            original_name="denied-conversation.pdf",
            conversation_id="conv-denied",
            uploaded_by_user_id=canonical_test_user_id("auth0|other"),
        ),
        _attachment_row(
            file_id="file_owner_unlinked",
            original_name="owner-unlinked.pdf",
            conversation_id=None,
            uploaded_by_user_id=canonical_test_user_id("auth0|owner"),
            estimated_tokens=None,
        ),
        _attachment_row(
            file_id="file_other_unlinked",
            original_name="other-unlinked.pdf",
            conversation_id=None,
            uploaded_by_user_id=canonical_test_user_id("auth0|other"),
        ),
    ]

    async def _search_attachment_files(**_kwargs):
        return rows

    access_calls: list[str] = []

    async def _require_conversation_access(conversation_id: str, user_id: str):
        assert user_id == canonical_test_user_id("auth0|owner")
        access_calls.append(conversation_id)
        if conversation_id == "conv-denied":
            raise HTTPException(status_code=404, detail="not found")

    monkeypatch.setattr(file_operations, "search_attachment_files", _search_attachment_files)
    monkeypatch.setattr(file_operations, "require_conversation_access", _require_conversation_access)
    clear_context()
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id=canonical_test_user_id("auth0|owner"),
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


async def test_search_attachments_does_not_trim_padded_conversation_ids(monkeypatch):
    rows = [
        _attachment_row(
            file_id="file_padded_conv",
            original_name="padded-conversation.pdf",
            conversation_id=" conv-ok ",
            uploaded_by_user_id=canonical_test_user_id("auth0|other"),
        )
    ]

    async def _search_attachment_files(**_kwargs):
        return rows

    async def _require_conversation_access(_conversation_id: str, _user_id: str):
        raise AssertionError("padded conversation_id should not be repaired for authorization")

    monkeypatch.setattr(file_operations, "search_attachment_files", _search_attachment_files)
    monkeypatch.setattr(file_operations, "require_conversation_access", _require_conversation_access)
    clear_context()
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id=canonical_test_user_id("auth0|owner"),
        is_tenant_admin=False,
    )

    try:
        output = await file_operations.search_attachments(limit=10)
    finally:
        clear_context()

    assert "padded-conversation.pdf" not in output


async def test_search_attachments_tenant_admin_can_see_all_results_without_row_access_checks(monkeypatch):
    rows = [
        _attachment_row(
            file_id="file_denied_conv",
            original_name="denied-conversation.pdf",
            conversation_id="conv-denied",
            uploaded_by_user_id=canonical_test_user_id("auth0|other"),
        ),
        _attachment_row(
            file_id="file_other_unlinked",
            original_name="other-unlinked.pdf",
            conversation_id=None,
            uploaded_by_user_id=canonical_test_user_id("auth0|other"),
        ),
    ]

    async def _search_attachment_files(**_kwargs):
        return rows

    async def _require_conversation_access(_conversation_id: str, _user_id: str):
        raise AssertionError("tenant admin path should not run per-conversation checks")

    monkeypatch.setattr(file_operations, "search_attachment_files", _search_attachment_files)
    monkeypatch.setattr(file_operations, "require_conversation_access", _require_conversation_access)
    clear_context()
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id=canonical_test_user_id("auth0|admin"),
        is_tenant_admin=True,
    )

    try:
        output = await file_operations.search_attachments(limit=10)
    finally:
        clear_context()

    assert "denied-conversation.pdf" in output
    assert "other-unlinked.pdf" in output


async def test_read_file_direct_uuid_requires_attachment_access(monkeypatch):
    file_id = "11111111-1111-4111-8111-111111111111"

    async def _get_attachment_metadata(_file_id: str, tenant: str | None = None):
        return {
            "original_name": "private.pdf",
            "file_type": ".pdf",
            "file_size": 128,
            "uploaded_at": "2026-05-03T12:00:00+00:00",
            "conversation_id": "conv-private",
            "uploaded_by_user_id": canonical_test_user_id("auth0|other"),
        }

    async def _get_attachment_content(_file_id: str, tenant: str | None = None):
        raise AssertionError("content fetch should not run before attachment access is authorized")

    async def _require_conversation_access(conversation_id: str, user_id: str):
        assert conversation_id == "conv-private"
        assert user_id == canonical_test_user_id("auth0|owner")
        raise HTTPException(status_code=404, detail="not found")

    monkeypatch.setattr(file_operations, "get_attachment_metadata", _get_attachment_metadata)
    monkeypatch.setattr(file_operations, "get_attachment_content", _get_attachment_content)
    monkeypatch.setattr(file_operations, "require_conversation_access", _require_conversation_access)
    clear_context()
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id=canonical_test_user_id("auth0|owner"),
        is_tenant_admin=False,
    )

    try:
        with pytest.raises(ToolError):
            await file_operations.read_file(file_id)
    finally:
        clear_context()


async def test_read_file_direct_uuid_authorizes_before_fetching_content(monkeypatch):
    file_id = "22222222-2222-4222-8222-222222222222"
    calls: list[tuple[str, str, str | None]] = []

    async def _get_attachment_metadata(_file_id: str, tenant: str | None = None):
        calls.append(("metadata", _file_id, tenant))
        return {
            "original_name": "allowed.pdf",
            "file_type": ".pdf",
            "file_size": 128,
            "uploaded_at": "2026-05-03T12:00:00+00:00",
            "conversation_id": "conv-allowed",
            "uploaded_by_user_id": canonical_test_user_id("auth0|other"),
        }

    async def _require_conversation_access(conversation_id: str, user_id: str):
        calls.append(("access", conversation_id, user_id))

    async def _get_attachment_content(_file_id: str, tenant: str | None = None):
        calls.append(("content", _file_id, tenant))
        return {
            "metadata": {
                "original_name": "allowed.pdf",
                "file_type": ".pdf",
                "file_size": 128,
                "uploaded_at": "2026-05-03T12:00:00+00:00",
                "conversation_id": "conv-allowed",
                "uploaded_by_user_id": canonical_test_user_id("auth0|other"),
            },
            "content": {"summary": "allowed", "text": "visible text"},
        }

    monkeypatch.setattr(file_operations, "get_attachment_metadata", _get_attachment_metadata)
    monkeypatch.setattr(file_operations, "require_conversation_access", _require_conversation_access)
    monkeypatch.setattr(file_operations, "get_attachment_content", _get_attachment_content)
    clear_context()
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id=canonical_test_user_id("auth0|owner"),
        is_tenant_admin=False,
    )

    try:
        output = await file_operations.read_file(file_id)
    finally:
        clear_context()

    assert calls == [
        ("metadata", file_id, "tenant-a"),
        ("access", "conv-allowed", canonical_test_user_id("auth0|owner")),
        ("content", file_id, "tenant-a"),
    ]
    assert "visible text" in output


async def test_file_tools_use_isolated_workspace(monkeypatch, tmp_path):
    monkeypatch.setattr(file_operations, "TOOL_WORKSPACE_BASE", tmp_path)
    ingested: dict = {}

    async def _ingest_bytes(**kwargs):
        ingested.update(kwargs)
        return {
            "file_id": "attachment-notes",
            "name": kwargs["filename"],
            "size": len(kwargs["content_bytes"]),
            "content_type": kwargs["content_type"],
        }

    monkeypatch.setattr(file_operations, "ingest_bytes", _ingest_bytes)
    clear_context()
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id=canonical_test_user_id("auth0|owner"),
        is_tenant_admin=False,
    )
    set_conversation_id("conversation-1")

    try:
        write_result = await file_operations.write_file("notes.txt", "hello world")
        edit_result = await file_operations.edit_file("notes.txt", " world", "")
        read_result = await file_operations.read_file("notes.txt")
        with pytest.raises(ToolError):
            await file_operations.read_file("/etc/passwd")
        with pytest.raises(ToolError):
            await file_operations.write_file(".env", "SECRET=value")
    finally:
        clear_context()

    assert write_result["message"] == "Successfully wrote 11 characters to notes.txt"
    assert write_result["path"] == "notes.txt"
    assert write_result["bytes_written"] == 11
    assert write_result["attachment"] == {
        "file_id": "attachment-notes",
        "name": "notes.txt",
        "size": 11,
        "content_type": "text/plain",
    }
    assert ingested["content_bytes"] == b"hello world"
    assert ingested["conversation_id"] == "conversation-1"
    assert ingested["source"] == "workspace_file"
    assert "Successfully edited" in edit_result
    assert read_result == "hello"
    workspace = (
        tmp_path / "tenant-a" / file_operations._safe_workspace_segment(canonical_test_user_id("auth0|owner"), "User")
    )
    output_file = workspace / "notes.txt"
    assert output_file.read_text() == "hello"
    assert workspace.stat().st_mode & 0o777 == 0o700
    assert output_file.stat().st_mode & 0o777 == 0o600


async def test_read_file_caps_workspace_content(monkeypatch, tmp_path):
    monkeypatch.setattr(file_operations, "TOOL_WORKSPACE_BASE", tmp_path)
    monkeypatch.setattr(file_operations, "MAX_FILE_READ_CHARS", 4)
    clear_context()
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id=canonical_test_user_id("auth0|owner"),
        is_tenant_admin=False,
    )

    try:
        workspace = (
            tmp_path
            / "tenant-a"
            / file_operations._safe_workspace_segment(canonical_test_user_id("auth0|owner"), "User")
        )
        workspace.mkdir(parents=True)
        (workspace / "large.txt").write_text("0123456789")
        output = await file_operations.read_file("large.txt")
    finally:
        clear_context()

    assert output == "0123... [truncated to first 4 chars] ..."


async def test_list_directory_allows_workspace_root(monkeypatch, tmp_path):
    monkeypatch.setattr(file_operations, "TOOL_WORKSPACE_BASE", tmp_path)

    async def _ingest_bytes(**kwargs):
        return {
            "file_id": "attachment-notes",
            "name": kwargs["filename"],
            "size": len(kwargs["content_bytes"]),
            "content_type": kwargs["content_type"],
        }

    monkeypatch.setattr(file_operations, "ingest_bytes", _ingest_bytes)
    clear_context()
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-a",
        user_id=canonical_test_user_id("auth0|owner"),
        is_tenant_admin=False,
    )

    try:
        await file_operations.write_file("notes.txt", "hello")
        output = await file_operations.list_directory(".")
    finally:
        clear_context()

    assert "notes.txt" in output
