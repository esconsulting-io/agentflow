from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
import pytest

import app.endpoints.document_viewer as document_viewer
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = pytest.mark.asyncio


def _auth_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|viewer-user"),
        email="viewer@example.com",
        tenant_name="test-tenant",
    )


def _patch_attachment_metadata(monkeypatch: pytest.MonkeyPatch, metadata: dict[str, Any]) -> None:
    async def _authorized_metadata(_file_id: str, _current_user: AuthenticatedPrincipal) -> dict[str, Any]:
        return metadata

    monkeypatch.setattr(document_viewer, "get_authorized_attachment_metadata", _authorized_metadata)


async def test_document_display_name_matches_canonical_kb_filename_for_root_url() -> None:
    assert document_viewer._document_display_name("https://github.com/", "https://github.com/") == "github.com"


class _FakeS3Service:
    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state

    async def download_file(self, s3_key: str, return_content: bool = False) -> bytes:
        self._state["downloads"].append({"s3_key": s3_key, "return_content": return_content})
        return b"# Viewer\nhello"

    async def get_file_metadata(self, s3_key: str) -> dict[str, Any]:
        self._state["metadata_keys"].append(s3_key)
        return {"size": 14, "last_modified": "2026-05-03T12:00:00Z"}


async def test_kb_document_viewer_uses_document_reference(monkeypatch: pytest.MonkeyPatch):
    state: dict[str, Any] = {"downloads": [], "metadata_keys": [], "s3_tenants": []}

    async def _authorized_kb(kb_id: str, current_user: AuthenticatedPrincipal):
        state["authorized"] = {"kb_id": kb_id, "tenant": current_user.tenant_name}
        return SimpleNamespace(id="kb-db-id")

    async def _document_reference(kb_id: str, document_id: str | None, file_path: str | None):
        state["reference"] = {"kb_id": kb_id, "document_id": document_id, "file_path": file_path}
        return {
            "document_id": "doc-1",
            "file_path": "uploads/report.md",
            "s3_key": "knowledge_bases/kb-db-id/report.md",
        }

    def _get_s3_service(tenant_name: str):
        state["s3_tenants"].append(tenant_name)
        return _FakeS3Service(state)

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_authorized_kb_from_database", _authorized_kb)
    monkeypatch.setattr(document_viewer, "lookup_kb_document_reference", _document_reference)
    monkeypatch.setattr(document_viewer, "get_s3_service", _get_s3_service)

    payload = await document_viewer.get_knowledge_base_document_view(
        current_user=_auth_user(),
        kb_id="kb-name-or-id",
        document_id="doc-1",
    )

    assert state["authorized"] == {"kb_id": "kb-name-or-id", "tenant": "test-tenant"}
    assert state["reference"] == {"kb_id": "kb-db-id", "document_id": "doc-1", "file_path": None}
    assert state["downloads"] == [{"s3_key": "knowledge_bases/kb-db-id/report.md", "return_content": True}]
    assert state["s3_tenants"] == ["test-tenant"]
    assert payload == {
        "filename": "report.md",
        "file_path": "uploads/report.md",
        "content": "# Viewer\nhello",
        "size": 14,
        "last_modified": "2026-05-03T12:00:00Z",
        "file_type": "MD",
        "media_type": "text/markdown",
        "document_id": "doc-1",
        "display_name": "report.md",
        "byte_size": 14,
        "viewer_locator": {
            "source": "knowledge_base",
            "kb_id": "kb-db-id",
            "document_id": "doc-1",
        },
        "encoding": "utf-8",
    }


async def test_kb_document_viewer_denies_scoped_managed_file_before_storage_read(
    monkeypatch: pytest.MonkeyPatch,
):
    async def _authorized_kb(_kb_id: str, _current_user: AuthenticatedPrincipal):
        return SimpleNamespace(id="kb-db-id")

    async def _document_reference(**_kwargs):
        return {
            "document_id": "doc-blocked",
            "file_path": "uploads/blocked.md",
            "s3_key": "knowledge_bases/kb-db-id/blocked.md",
        }

    async def _unexpected_storage_read(**_kwargs):
        raise AssertionError("scoped file denial must happen before the storage read")

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_authorized_kb_from_database", _authorized_kb)
    monkeypatch.setattr(document_viewer, "lookup_kb_document_reference", _document_reference)
    monkeypatch.setattr(document_viewer, "runtime_managed_file_is_enabled", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(document_viewer, "read_kb_source_object", _unexpected_storage_read)

    with pytest.raises(HTTPException) as exc_info:
        await document_viewer.get_knowledge_base_document_view(
            current_user=_auth_user(),
            kb_id="kb-db-id",
            document_id="doc-blocked",
        )

    assert exc_info.value.status_code == 404


async def test_kb_document_viewer_rejects_url_document_without_s3(monkeypatch: pytest.MonkeyPatch):
    state: dict[str, Any] = {}

    async def _authorized_kb(kb_id: str, _current_user: AuthenticatedPrincipal):
        state["authorized_kb_id"] = kb_id
        return SimpleNamespace(id="kb-db-id")

    async def _document_reference(kb_id: str, document_id: str | None, file_path: str | None):
        return {
            "document_id": "doc-url",
            "file_path": "https://github.com/docs",
            "s3_key": "",
            "source_type": "website",
        }

    def _get_s3_service(_tenant_name: str):
        raise AssertionError("URL-backed documents without a stored S3 key must not reach S3")

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_authorized_kb_from_database", _authorized_kb)
    monkeypatch.setattr(document_viewer, "lookup_kb_document_reference", _document_reference)
    monkeypatch.setattr(document_viewer, "get_s3_service", _get_s3_service)

    with pytest.raises(HTTPException) as exc_info:
        await document_viewer.get_knowledge_base_document_view(
            current_user=_auth_user(),
            kb_id="kb-name-or-id",
            document_id="doc-url",
            file_path="https://github.com/docs",
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "kb_source_object_unavailable"


async def test_kb_document_viewer_keeps_authoritative_metadata_on_s3_path(monkeypatch: pytest.MonkeyPatch):
    state: dict[str, Any] = {"downloads": [], "metadata_keys": []}

    async def _authorized_kb(_kb_id: str, _current_user: AuthenticatedPrincipal):
        return SimpleNamespace(id="kb-db-id", source_type="website")

    async def _document_reference(*, kb_id: str, document_id: str | None, file_path: str | None):
        return {
            "document_id": "doc-html",
            "file_path": "uploads/page.html",
            "s3_key": "knowledge_bases/kb-db-id/page.html",
            "source_type": "website",
            "media_type": "text/html",
        }

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_authorized_kb_from_database", _authorized_kb)
    monkeypatch.setattr(document_viewer, "lookup_kb_document_reference", _document_reference)
    monkeypatch.setattr(document_viewer, "get_s3_service", lambda _tenant: _FakeS3Service(state))

    payload = await document_viewer.get_knowledge_base_document_view(
        current_user=_auth_user(),
        kb_id="kb-1",
        document_id="doc-html",
        file_path="uploads/page.html",
    )

    assert payload["file_type"] == "HTML"
    assert payload["media_type"] == "text/html"
    assert payload["source_type"] == "website"
    assert payload["viewer_locator"] == {
        "source": "knowledge_base",
        "kb_id": "kb-db-id",
        "document_id": "doc-html",
    }


async def test_kb_document_viewer_s3_path_uses_canonical_url_name(monkeypatch: pytest.MonkeyPatch):
    state: dict[str, Any] = {"downloads": [], "metadata_keys": []}

    async def _authorized_kb(_kb_id: str, _current_user: AuthenticatedPrincipal):
        return SimpleNamespace(id="kb-db-id", source_type="website")

    async def _document_reference(*, kb_id: str, document_id: str | None, file_path: str | None):
        return {
            "document_id": "doc-url",
            "file_path": "https://github.com/",
            "s3_key": "knowledge_bases/kb-db-id/github-com.html",
            "source_type": "website",
        }

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_authorized_kb_from_database", _authorized_kb)
    monkeypatch.setattr(document_viewer, "lookup_kb_document_reference", _document_reference)
    monkeypatch.setattr(document_viewer, "get_s3_service", lambda _tenant: _FakeS3Service(state))

    payload = await document_viewer.get_knowledge_base_document_view(
        current_user=_auth_user(),
        kb_id="kb-1",
        document_id="doc-url",
    )

    assert state["downloads"] == [{"s3_key": "knowledge_bases/kb-db-id/github-com.html", "return_content": True}]
    assert payload["filename"] == "github.com"
    assert payload["display_name"] == "github.com"
    assert payload["file_type"] == "HTML"
    assert payload["media_type"] == "text/html"


async def test_kb_document_viewer_rejects_chunk_backed_document_without_s3(
    monkeypatch: pytest.MonkeyPatch,
):
    async def _authorized_kb(_kb_id: str, _current_user: AuthenticatedPrincipal):
        return SimpleNamespace(id="kb-db-id")

    async def _document_reference(*, kb_id: str, document_id: str | None, file_path: str | None):
        return {
            "document_id": "doc-1",
            "file_path": "operations_handbook.txt",
            "s3_key": "",
            "source_type": "text",
        }

    def _get_s3_service(_tenant_name: str):
        raise AssertionError("chunk-backed documents without a stored S3 key must not reach S3")

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_authorized_kb_from_database", _authorized_kb)
    monkeypatch.setattr(document_viewer, "lookup_kb_document_reference", _document_reference)
    monkeypatch.setattr(document_viewer, "get_s3_service", _get_s3_service)

    with pytest.raises(HTTPException) as exc_info:
        await document_viewer.get_knowledge_base_document_view(
            current_user=_auth_user(),
            kb_id="kb-1",
            document_id="doc-1",
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "kb_source_object_unavailable"


async def test_kb_document_viewer_rejects_explicit_file_path_without_authorized_source(
    monkeypatch: pytest.MonkeyPatch,
):
    async def _authorized_kb(_kb_id: str, _current_user: AuthenticatedPrincipal):
        return SimpleNamespace(id="kb-db-id")

    async def _document_reference(*, kb_id: str, document_id: str | None, file_path: str | None):
        return {"document_id": "doc-1", "file_path": "uploads/doc.md", "s3_key": ""}

    def _get_s3_service(_tenant_name: str):
        raise AssertionError("an explicit file path must not infer an S3 key")

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_authorized_kb_from_database", _authorized_kb)
    monkeypatch.setattr(document_viewer, "lookup_kb_document_reference", _document_reference)
    monkeypatch.setattr(document_viewer, "get_s3_service", _get_s3_service)

    with pytest.raises(HTTPException) as exc_info:
        await document_viewer.get_knowledge_base_document_view(
            current_user=_auth_user(),
            kb_id="kb-1",
            document_id="doc-1",
            file_path="uploads/doc.md",
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "kb_source_object_unavailable"


async def test_kb_document_viewer_prefers_authoritative_s3_over_reconstruction(
    monkeypatch: pytest.MonkeyPatch,
):
    state: dict[str, Any] = {"downloads": [], "metadata_keys": []}

    async def _authorized_kb(_kb_id: str, _current_user: AuthenticatedPrincipal):
        return SimpleNamespace(id="kb-db-id")

    async def _document_reference(*, kb_id: str, document_id: str | None, file_path: str | None):
        return {
            "document_id": "doc-url",
            "file_path": "https://github.com/docs",
            "s3_key": "knowledge_bases/kb-db-id/docs.html",
            "source_type": "website",
        }

    def _get_s3_service(_tenant_name: str):
        return _FakeS3Service(state)

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_authorized_kb_from_database", _authorized_kb)
    monkeypatch.setattr(document_viewer, "lookup_kb_document_reference", _document_reference)
    monkeypatch.setattr(document_viewer, "get_s3_service", _get_s3_service)

    payload = await document_viewer.get_knowledge_base_document_view(
        current_user=_auth_user(),
        kb_id="kb-1",
        document_id="doc-url",
    )

    assert state["downloads"] == [{"s3_key": "knowledge_bases/kb-db-id/docs.html", "return_content": True}]
    assert payload["file_type"] == "HTML"


async def test_kb_default_website_source_does_not_reconstruct_uploaded_document_with_s3_key(
    monkeypatch: pytest.MonkeyPatch,
):
    state: dict[str, Any] = {"downloads": [], "metadata_keys": []}

    async def _authorized_kb(_kb_id: str, _current_user: AuthenticatedPrincipal):
        return SimpleNamespace(id="kb-db-id", source_type="website")

    async def _document_reference(*, kb_id: str, document_id: str | None, file_path: str | None):
        return {
            "document_id": "doc-upload",
            "file_path": "uploads/report.md",
            "s3_key": "knowledge_bases/kb-db-id/report.md",
        }

    def _get_s3_service(_tenant_name: str):
        return _FakeS3Service(state)

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_authorized_kb_from_database", _authorized_kb)
    monkeypatch.setattr(document_viewer, "lookup_kb_document_reference", _document_reference)
    monkeypatch.setattr(document_viewer, "get_s3_service", _get_s3_service)

    payload = await document_viewer.get_knowledge_base_document_view(
        current_user=_auth_user(),
        kb_id="kb-1",
        document_id="doc-upload",
    )

    assert state["downloads"] == [{"s3_key": "knowledge_bases/kb-db-id/report.md", "return_content": True}]
    assert payload["file_type"] == "MD"
    assert payload["media_type"] == "text/markdown"
    assert payload.get("source_type") is None


async def test_kb_document_viewer_rejects_exact_document_without_source_or_s3_key(
    monkeypatch: pytest.MonkeyPatch,
):
    async def _authorized_kb(_kb_id: str, _current_user: AuthenticatedPrincipal):
        return SimpleNamespace(id="kb-db-id", source_type="website")

    async def _document_reference(*, kb_id: str, document_id: str | None, file_path: str | None):
        return {
            "document_id": "doc-upload",
            "file_path": "uploads/report.md",
            "s3_key": "",
        }

    def _get_s3_service(_tenant_name: str):
        raise AssertionError("an exact document without an authorized source must not guess an S3 key")

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_authorized_kb_from_database", _authorized_kb)
    monkeypatch.setattr(document_viewer, "lookup_kb_document_reference", _document_reference)
    monkeypatch.setattr(document_viewer, "get_s3_service", _get_s3_service)

    with pytest.raises(HTTPException) as exc_info:
        await document_viewer.get_knowledge_base_document_view(
            current_user=_auth_user(),
            kb_id="kb-1",
            document_id="doc-upload",
            file_path="uploads/report.md",
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "kb_source_object_unavailable"


async def test_kb_document_viewer_rejects_legacy_website_url_without_source_object(
    monkeypatch: pytest.MonkeyPatch,
):
    async def _authorized_kb(_kb_id: str, _current_user: AuthenticatedPrincipal):
        return SimpleNamespace(id="kb-db-id", source_type="website")

    async def _document_reference(*, kb_id: str, document_id: str | None, file_path: str | None):
        return {
            "document_id": "doc-legacy-url",
            "file_path": "https://github.com/",
            "s3_key": "",
        }

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_authorized_kb_from_database", _authorized_kb)
    monkeypatch.setattr(document_viewer, "lookup_kb_document_reference", _document_reference)

    with pytest.raises(HTTPException) as exc_info:
        await document_viewer.get_knowledge_base_document_view(
            current_user=_auth_user(),
            kb_id="kb-1",
            document_id="doc-legacy-url",
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "kb_source_object_unavailable"


async def test_kb_document_viewer_keeps_storage_outage_distinct_from_missing_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _authorized_kb(_kb_id: str, _current_user: AuthenticatedPrincipal):
        return SimpleNamespace(id="kb-db-id", source_type="website")

    async def _document_reference(*, kb_id: str, document_id: str | None, file_path: str | None):
        return {
            "document_id": "doc-store-outage",
            "file_path": "https://github.com/",
            "s3_key": "knowledge_bases/kb-db-id/doc-store-outage.txt",
        }

    async def _unavailable_source(**_kwargs):
        raise document_viewer.KBSourceObjectStoreError(kb_id="kb-db-id", document_id="doc-store-outage")

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_authorized_kb_from_database", _authorized_kb)
    monkeypatch.setattr(document_viewer, "lookup_kb_document_reference", _document_reference)
    monkeypatch.setattr(document_viewer, "read_kb_source_object", _unavailable_source)

    with pytest.raises(HTTPException) as exc_info:
        await document_viewer.get_knowledge_base_document_view(
            current_user=_auth_user(),
            kb_id="kb-1",
            document_id="doc-store-outage",
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail["code"] == "kb_source_store_unavailable"


async def test_kb_document_viewer_rejects_legacy_url_without_document_reference(
    monkeypatch: pytest.MonkeyPatch,
):
    async def _authorized_kb(_kb_id: str, _current_user: AuthenticatedPrincipal):
        return SimpleNamespace(id="kb-db-id", source_type="website")

    async def _document_reference(*, kb_id: str, document_id: str | None, file_path: str | None):
        return None

    def _get_s3_service(_tenant_name: str):
        raise AssertionError("a URL without an exact document reference must not infer an S3 key")

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_authorized_kb_from_database", _authorized_kb)
    monkeypatch.setattr(document_viewer, "lookup_kb_document_reference", _document_reference)
    monkeypatch.setattr(document_viewer, "get_s3_service", _get_s3_service)

    with pytest.raises(HTTPException) as exc_info:
        await document_viewer.get_knowledge_base_document_view(
            current_user=_auth_user(),
            kb_id="kb-1",
            file_path="https://example.com/docs",
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Document 'https://example.com/docs' has no authorized viewer source"


async def test_kb_document_viewer_rejects_file_path_without_exact_document_reference(
    monkeypatch: pytest.MonkeyPatch,
):

    async def _authorized_kb(kb_id: str, _current_user: AuthenticatedPrincipal):
        return SimpleNamespace(id=f"resolved-{kb_id}")

    def _get_s3_service(_tenant_name: str):
        raise AssertionError("a file path without an exact document reference must not infer an S3 key")

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_authorized_kb_from_database", _authorized_kb)
    monkeypatch.setattr(document_viewer, "get_s3_service", _get_s3_service)

    async def _document_reference(**_kwargs: Any):
        return None

    monkeypatch.setattr(document_viewer, "lookup_kb_document_reference", _document_reference)

    with pytest.raises(HTTPException) as exc_info:
        await document_viewer.get_knowledge_base_document_view(
            current_user=_auth_user(),
            kb_id="kb-1",
            file_path="nested/source.txt",
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Document 'nested/source.txt' has no authorized viewer source"


async def test_kb_document_viewer_requires_document_locator(monkeypatch: pytest.MonkeyPatch):
    async def _authorized_kb(_kb_id: str, _current_user: AuthenticatedPrincipal):
        return SimpleNamespace(id="kb-1")

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_authorized_kb_from_database", _authorized_kb)

    with pytest.raises(HTTPException) as exc_info:
        await document_viewer.get_knowledge_base_document_view(current_user=_auth_user(), kb_id="kb-1")

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "document_id or file_path is required"


async def test_kb_document_viewer_rejects_padded_kb_id_before_authorization(monkeypatch: pytest.MonkeyPatch):
    async def _authorized_kb(_kb_id: str, _current_user: AuthenticatedPrincipal):
        raise AssertionError("KB authorization should not run for padded kb_id")

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_authorized_kb_from_database", _authorized_kb)

    with pytest.raises(HTTPException) as exc_info:
        await document_viewer.get_knowledge_base_document_view(
            current_user=_auth_user(),
            kb_id=" kb-1 ",
            document_id="doc-1",
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "kb_id cannot include leading or trailing whitespace"


async def test_kb_document_viewer_rejects_padded_document_id_before_authorization(monkeypatch: pytest.MonkeyPatch):
    async def _authorized_kb(_kb_id: str, _current_user: AuthenticatedPrincipal):
        raise AssertionError("KB authorization should not run for padded document_id")

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_authorized_kb_from_database", _authorized_kb)

    with pytest.raises(HTTPException) as exc_info:
        await document_viewer.get_knowledge_base_document_view(
            current_user=_auth_user(),
            kb_id="kb-1",
            document_id=" doc-1 ",
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "document_id cannot include leading or trailing whitespace"


async def test_kb_document_viewer_rejects_padded_file_path_before_authorization(monkeypatch: pytest.MonkeyPatch):
    async def _authorized_kb(_kb_id: str, _current_user: AuthenticatedPrincipal):
        raise AssertionError("KB authorization should not run for padded file_path")

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_authorized_kb_from_database", _authorized_kb)

    with pytest.raises(HTTPException) as exc_info:
        await document_viewer.get_knowledge_base_document_view(
            current_user=_auth_user(),
            kb_id="kb-1",
            file_path=" nested/source.txt ",
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "file_path cannot include leading or trailing whitespace"


async def test_kb_document_viewer_raises_when_document_id_is_unknown(monkeypatch: pytest.MonkeyPatch):
    async def _authorized_kb(_kb_id: str, _current_user: AuthenticatedPrincipal):
        return SimpleNamespace(id="kb-1")

    async def _document_reference(kb_id: str, document_id: str | None, file_path: str | None):
        return None

    monkeypatch.setattr("app.endpoints.knowledge_bases.helpers.get_authorized_kb_from_database", _authorized_kb)
    monkeypatch.setattr(document_viewer, "lookup_kb_document_reference", _document_reference)

    with pytest.raises(HTTPException) as exc_info:
        await document_viewer.get_knowledge_base_document_view(
            current_user=_auth_user(),
            kb_id="kb-1",
            document_id="missing-doc",
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Document 'missing-doc' not found"


async def test_attachment_document_viewer_returns_standard_payload(monkeypatch: pytest.MonkeyPatch):
    state: dict[str, Any] = {"content_calls": [], "metadata_calls": []}
    reference_message_id = RealTestDataFactory.create_unique_id("destination-message")
    metadata = {
        "original_name": "brief.pdf",
        "file_type": ".pdf",
        "file_size": 21,
        "uploaded_at": "2026-05-03T12:30:00Z",
        "agent_id": "agent-1",
        "content_preview_truncated": True,
    }

    async def _get_attachment_content(file_id: str, tenant: str | None = None, **_kwargs):
        state["content_calls"].append({"file_id": file_id, "tenant": tenant})
        return {
            "metadata": metadata,
            "content": {"text": "attachment text", "summary": "attachment summary"},
        }

    async def _authorized_metadata(
        file_id: str,
        current_user: AuthenticatedPrincipal,
        *,
        reference_message_id: str | None = None,
    ) -> dict[str, Any]:
        state["metadata_calls"].append((file_id, current_user.user_id, reference_message_id))
        return metadata

    monkeypatch.setattr(document_viewer, "get_authorized_attachment_metadata", _authorized_metadata)
    monkeypatch.setattr(document_viewer, "get_attachment_content", _get_attachment_content)

    payload = await document_viewer.get_attachment_document_view(
        current_user=_auth_user(),
        file_id="file-1",
        reference_message_id=reference_message_id,
    )

    assert state["metadata_calls"] == [("file-1", canonical_test_user_id("auth0|viewer-user"), reference_message_id)]
    assert state["content_calls"] == [{"file_id": "file-1", "tenant": "test-tenant"}]
    assert payload == {
        "filename": "brief.pdf",
        "file_path": "attachment/file-1",
        "content": "attachment text",
        "size": 21,
        "last_modified": "2026-05-03T12:30:00Z",
        "file_type": "pdf",
        "encoding": "utf-8",
        "summary": "attachment summary",
        "processing_status": "ready",
        "content_preview_truncated": True,
    }


async def test_attachment_document_viewer_rejects_padded_file_id_before_metadata(monkeypatch: pytest.MonkeyPatch):
    async def _authorized_metadata(_file_id: str, _current_user: AuthenticatedPrincipal) -> dict[str, Any]:
        raise AssertionError("attachment metadata lookup should not run for padded file_id")

    monkeypatch.setattr(document_viewer, "get_authorized_attachment_metadata", _authorized_metadata)

    with pytest.raises(HTTPException) as exc_info:
        await document_viewer.get_attachment_document_view(current_user=_auth_user(), file_id=" file-1 ")

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "file_id cannot include leading or trailing whitespace"


async def test_attachment_document_viewer_exposes_unavailable_processing_state(
    monkeypatch: pytest.MonkeyPatch,
):
    metadata = {
        "original_name": "broken.txt",
        "file_type": ".txt",
        "file_size": 21,
        "uploaded_at": "2026-05-03T12:30:00Z",
        "agent_id": "agent-1",
        "processing_status": "unavailable",
        "processing_error_code": "parse_failed",
        "processing_error": "Text extraction failed",
    }

    async def _get_attachment_content(_file_id: str, tenant: str | None = None, **_kwargs):  # noqa: ARG001
        return {
            "metadata": metadata,
            "content": {"text": "", "summary": "Text extraction failed"},
        }

    _patch_attachment_metadata(monkeypatch, metadata)
    monkeypatch.setattr(document_viewer, "get_attachment_content", _get_attachment_content)

    payload = await document_viewer.get_attachment_document_view(current_user=_auth_user(), file_id="file-1")

    assert payload["content"] == ""
    assert payload["processing_status"] == "unavailable"
    assert payload["processing_error_code"] == "parse_failed"
    assert payload["processing_error"] == "Text extraction failed"


async def test_attachment_document_viewer_rejects_padded_agent_id_before_lookup(monkeypatch: pytest.MonkeyPatch):
    metadata = {
        "original_name": "brief.pdf",
        "file_type": ".pdf",
        "file_size": 21,
        "uploaded_at": "2026-05-03T12:30:00Z",
        "agent_id": "agent-1",
    }

    async def _get_agent_by_id(_agent_id: str):
        raise AssertionError("agent lookup should not run for padded agent_id")

    _patch_attachment_metadata(monkeypatch, metadata)
    monkeypatch.setattr(document_viewer, "get_agent_by_id", _get_agent_by_id)

    with pytest.raises(HTTPException) as exc_info:
        await document_viewer.get_attachment_document_view(
            current_user=_auth_user(),
            file_id="file-1",
            agent_id=" agent-1 ",
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "agent_id cannot include leading or trailing whitespace"


async def test_attachment_document_viewer_preserves_null_summary(monkeypatch: pytest.MonkeyPatch):
    metadata = {
        "original_name": "brief.pdf",
        "file_type": ".pdf",
        "file_size": 21,
        "uploaded_at": "2026-05-03T12:30:00Z",
        "agent_id": "agent-1",
    }

    async def _get_attachment_content(_file_id: str, tenant: str | None = None, **_kwargs):
        return {
            "metadata": metadata,
            "content": {"text": "attachment text", "summary": None},
        }

    _patch_attachment_metadata(monkeypatch, metadata)
    monkeypatch.setattr(document_viewer, "get_attachment_content", _get_attachment_content)

    payload = await document_viewer.get_attachment_document_view(current_user=_auth_user(), file_id="file-1")

    assert "summary" in payload
    assert payload["summary"] is None


async def test_agent_scoped_attachment_document_viewer_rejects_mismatched_agent(monkeypatch: pytest.MonkeyPatch):
    metadata = {
        "original_name": "brief.pdf",
        "file_type": ".pdf",
        "file_size": 21,
        "uploaded_at": "2026-05-03T12:30:00Z",
        "agent_id": "different-agent",
    }

    async def _get_agent_by_id(agent_id: str):
        return SimpleNamespace(id=agent_id)

    async def _get_attachment_content(_file_id: str, tenant: str | None = None, **_kwargs):
        return {
            "metadata": metadata,
            "content": {"text": "attachment text", "summary": "attachment summary"},
        }

    _patch_attachment_metadata(monkeypatch, metadata)
    monkeypatch.setattr(document_viewer, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(document_viewer, "get_attachment_content", _get_attachment_content)

    with pytest.raises(HTTPException) as exc_info:
        await document_viewer.get_attachment_document_view(
            current_user=_auth_user(),
            file_id="file-1",
            agent_id="agent-1",
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Attachment belongs to different agent"


async def test_agent_scoped_attachment_document_viewer_uses_resolved_agent_id(monkeypatch: pytest.MonkeyPatch):
    metadata = {
        "original_name": "brief.pdf",
        "file_type": ".pdf",
        "file_size": 21,
        "uploaded_at": "2026-05-03T12:30:00Z",
        "agent_id": "agent-db-id",
    }

    async def _get_agent_by_id(agent_id: str):
        return SimpleNamespace(name=agent_id, _db_agent_id="agent-db-id")

    async def _get_attachment_content(_file_id: str, tenant: str | None = None, **_kwargs):
        return {
            "metadata": metadata,
            "content": {"text": "attachment text", "summary": "attachment summary"},
        }

    _patch_attachment_metadata(monkeypatch, metadata)
    monkeypatch.setattr(document_viewer, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(document_viewer, "get_attachment_content", _get_attachment_content)

    payload = await document_viewer.get_attachment_document_view(
        current_user=_auth_user(),
        file_id="file-1",
        agent_id="MainAgent",
    )

    assert payload["filename"] == "brief.pdf"
    assert payload["content"] == "attachment text"


async def test_canonical_document_viewer_route_dispatches_to_kb_viewer(monkeypatch: pytest.MonkeyPatch):
    from app.asgi import app

    state: dict[str, Any] = {}
    expected = {
        "filename": "source.md",
        "file_path": "source.md",
        "content": "text",
        "size": 4,
        "last_modified": None,
        "file_type": "MD",
        "encoding": "utf-8",
        "processing_status": "ready",
    }

    async def _current_user() -> AuthenticatedPrincipal:
        return _auth_user()

    async def _get_viewer(**kwargs: Any):
        state.update(kwargs)
        return expected

    previous_user_override = app.dependency_overrides.get(get_current_user)
    app.dependency_overrides[get_current_user] = _current_user
    monkeypatch.setattr(document_viewer, "get_knowledge_base_document_view", _get_viewer)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/v1/documents/viewer",
                params={"source": "knowledge_base", "kb_id": "kb-1", "document_id": "doc-1"},
            )
    finally:
        if previous_user_override is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = previous_user_override

    expected_response = {key: value for key, value in expected.items() if value is not None}
    expected_response["content_preview_truncated"] = False
    assert response.status_code == 200
    assert response.json() == expected_response
    assert state == {"current_user": _auth_user(), "kb_id": "kb-1", "document_id": "doc-1", "file_path": None}


async def test_canonical_document_viewer_route_dispatches_to_attachment_viewer(monkeypatch: pytest.MonkeyPatch):
    from app.asgi import app

    async def _current_user() -> AuthenticatedPrincipal:
        return _auth_user()

    metadata = {
        "original_name": "brief.txt",
        "file_type": ".txt",
        "file_size": 21,
        "uploaded_at": "2026-05-03T12:30:00Z",
        "agent_id": "agent-1",
    }

    async def _get_attachment_content(file_id: str, tenant: str | None = None, **_kwargs):
        return {
            "metadata": metadata,
            "content": {"text": "attachment text", "summary": "attachment summary"},
        }

    previous_user_override = app.dependency_overrides.get(get_current_user)
    app.dependency_overrides[get_current_user] = _current_user
    _patch_attachment_metadata(monkeypatch, metadata)
    monkeypatch.setattr(document_viewer, "get_attachment_content", _get_attachment_content)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(
                "/api/v1/documents/viewer",
                params={"source": "attachment", "file_id": "file-1"},
            )
    finally:
        if previous_user_override is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = previous_user_override

    assert response.status_code == 200
    assert response.json() == {
        "filename": "brief.txt",
        "file_path": "attachment/file-1",
        "content": "attachment text",
        "size": 21,
        "last_modified": "2026-05-03T12:30:00Z",
        "file_type": "txt",
        "encoding": "utf-8",
        "summary": "attachment summary",
        "processing_status": "ready",
        "content_preview_truncated": False,
    }
