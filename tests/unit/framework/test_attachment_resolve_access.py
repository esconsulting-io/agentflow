from __future__ import annotations

from typing import Any

import pytest

from agentflow_core.attachments import resolve as resolve_module
from agentflow_core.exceptions import ToolError

pytestmark = [pytest.mark.asyncio]

_FILE_ID = "550e8400-e29b-41d4-a716-446655440000"


async def test_resolve_file_attachments_requires_context_access_before_download(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []
    metadata_tenants: list[str | None] = []

    monkeypatch.setattr(resolve_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(resolve_module, "get_user_id", lambda: "auth0|owner")
    monkeypatch.setattr(resolve_module, "has_attachment_admin_access", lambda: False)

    async def _metadata(file_id: str, tenant: str | None = None) -> dict[str, Any]:
        metadata_tenants.append(tenant)
        return {"s3_key": "attachments/file.txt", "original_name": "file.txt", "uploaded_by_user_id": "auth0|owner"}

    class _S3:
        async def download_file(self, key: str, return_content: bool = False) -> bytes:
            calls.append((key, str(return_content)))
            return b"hello"

    monkeypatch.setattr(resolve_module, "get_attachment_metadata", _metadata)
    monkeypatch.setattr(resolve_module, "get_s3_service", lambda _tenant: _S3())

    resolved = await resolve_module.resolve_file_attachments([_FILE_ID], tool_name="tool")

    assert calls == [("attachments/file.txt", "True")]
    assert metadata_tenants == ["tenant-a"]
    assert resolved[0]["contentBase64"] == "aGVsbG8="


async def test_resolve_file_attachments_rejects_non_string_ids_before_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(resolve_module, "get_tenant_id", lambda: "tenant-a")

    async def _metadata(_file_id: str, tenant: str | None = None) -> dict[str, Any]:  # noqa: ARG001
        raise AssertionError("metadata lookup should not run for invalid file IDs")

    monkeypatch.setattr(resolve_module, "get_attachment_metadata", _metadata)

    with pytest.raises(ToolError, match="attachment file_id must be a string"):
        await resolve_module.resolve_file_attachments([123], tool_name="tool")  # type: ignore[list-item]


async def test_resolve_file_attachments_rejects_padded_ids_before_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(resolve_module, "get_tenant_id", lambda: "tenant-a")

    async def _metadata(_file_id: str, tenant: str | None = None) -> dict[str, Any]:  # noqa: ARG001
        raise AssertionError("metadata lookup should not run for padded file IDs")

    monkeypatch.setattr(resolve_module, "get_attachment_metadata", _metadata)

    with pytest.raises(ToolError, match="attachment file_id cannot include surrounding whitespace"):
        await resolve_module.resolve_file_attachments([f" {_FILE_ID} "], tool_name="tool")


async def test_resolve_file_attachments_rejects_blank_ids_before_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(resolve_module, "get_tenant_id", lambda: "tenant-a")

    async def _metadata(_file_id: str, tenant: str | None = None) -> dict[str, Any]:  # noqa: ARG001
        raise AssertionError("metadata lookup should not run for blank file IDs")

    monkeypatch.setattr(resolve_module, "get_attachment_metadata", _metadata)

    with pytest.raises(ToolError, match="attachment file_id cannot include surrounding whitespace"):
        await resolve_module.resolve_file_attachments(["   "], tool_name="tool")


async def test_resolve_file_attachments_does_not_download_unauthorized_attachment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s3_requested = False

    monkeypatch.setattr(resolve_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(resolve_module, "get_user_id", lambda: "auth0|other")
    monkeypatch.setattr(resolve_module, "has_attachment_admin_access", lambda: False)

    async def _metadata(file_id: str, tenant: str | None = None) -> dict[str, Any]:  # noqa: ARG001
        return {"s3_key": "attachments/file.txt", "original_name": "file.txt", "uploaded_by_user_id": "auth0|owner"}

    def _get_s3_service(_tenant: str) -> Any:
        nonlocal s3_requested
        s3_requested = True
        raise AssertionError("S3 should not be touched for unauthorized attachments")

    monkeypatch.setattr(resolve_module, "get_attachment_metadata", _metadata)
    monkeypatch.setattr(resolve_module, "get_s3_service", _get_s3_service)

    with pytest.raises(ToolError, match="Attachment access denied for UUID") as exc_info:
        await resolve_module.resolve_file_attachments([_FILE_ID], tool_name="tool")
    assert exc_info.value.error_type == "ACCESS_DENIED"
    assert s3_requested is False


async def test_resolve_file_attachments_does_not_trim_padded_metadata_conversation_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s3_requested = False

    monkeypatch.setattr(resolve_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(resolve_module, "get_user_id", lambda: "auth0|owner")
    monkeypatch.setattr(resolve_module, "has_attachment_admin_access", lambda: False)

    async def _metadata(file_id: str, tenant: str | None = None) -> dict[str, Any]:  # noqa: ARG001
        return {
            "s3_key": "attachments/file.txt",
            "original_name": "file.txt",
            "conversation_id": " conv-ok ",
            "uploaded_by_user_id": "auth0|other",
        }

    async def _get_accessible_conversation_ids(*_args: Any, **_kwargs: Any) -> set[str]:
        raise AssertionError("padded conversation_id should not be repaired for authorization")

    def _get_s3_service(_tenant: str) -> Any:
        nonlocal s3_requested
        s3_requested = True
        raise AssertionError("S3 should not be touched for unauthorized attachments")

    monkeypatch.setattr(resolve_module, "get_attachment_metadata", _metadata)
    monkeypatch.setattr(resolve_module, "get_accessible_conversation_ids", _get_accessible_conversation_ids)
    monkeypatch.setattr(resolve_module, "get_s3_service", _get_s3_service)

    with pytest.raises(ToolError, match="Attachment access denied for UUID") as exc_info:
        await resolve_module.resolve_file_attachments([_FILE_ID], tool_name="tool")
    assert exc_info.value.error_type == "ACCESS_DENIED"
    assert s3_requested is False


@pytest.mark.parametrize(
    "signed_scopes,principal_tenant,ambient_admin,expected",
    [
        ((), "tenant-a", True, False),
        (("agentflow:admin",), "tenant-a", False, True),
        (("agentflow:admin",), "tenant-b", True, False),
    ],
)
async def test_attachment_admin_authority_uses_signed_scope_and_bound_tenant(
    monkeypatch, signed_scopes, principal_tenant, ambient_admin, expected
):
    from agentflow_core.identity.principal import current_is_tenant_admin
    from tests.fixtures.principals import authenticated_principal_fixture

    principal = authenticated_principal_fixture(
        user_id="attachment-reader", tenant_name=principal_tenant, role="admin", token_scopes=signed_scopes
    )
    monkeypatch.setattr(resolve_module, "get_auth_principal", lambda: principal)
    monkeypatch.setattr(resolve_module, "get_tenant_id", lambda: "tenant-a")
    token = current_is_tenant_admin.set(ambient_admin)
    try:
        assert resolve_module.has_attachment_admin_access() is expected
    finally:
        current_is_tenant_admin.reset(token)
