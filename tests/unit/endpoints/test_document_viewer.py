from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
import pytest

from agentflow_core.app.api_errors import ApiError, api_error_handler
import agentflow_core.app.endpoints.document_viewer as document_viewer
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.sources import slide_deck
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("source", ["attachment", "knowledge_base"])
async def test_slide_preview_serves_authorized_cached_pdf(monkeypatch, source):
    """Both viewers read the original-bound PDF, without conversion on GET."""
    app = _viewer_app()
    app.dependency_overrides[get_current_user] = _auth_user
    metadata = {"original_name": "Banking.pptx", "s3_key": "original", "content_hash": "a" * 64}
    authorization = AsyncMock(return_value=metadata)
    monkeypatch.setattr(document_viewer, "get_authorized_attachment_metadata", authorization)
    kb_id = "7f1d2a4c-0b8e-4f53-9a61-2d5c8e3b9f10"
    kb_authorization = AsyncMock(return_value=SimpleNamespace(id=kb_id))
    monkeypatch.setattr(document_viewer, "get_authorized_kb_from_database", kb_authorization)
    original_lookup = AsyncMock(
        return_value=SimpleNamespace(
            document_id="doc",
            original_filename="Banking.pptx",
            source_file="Banking.pptx",
            indexed_filename=None,
            legacy=False,
            object_key="original",
            checksum_sha256="a" * 64,
        )
    )
    monkeypatch.setattr(document_viewer, "lookup_kb_original_reference", original_lookup)
    load = AsyncMock(return_value=SimpleNamespace(pdf=b"%PDF-cached-slides"))
    monkeypatch.setattr(document_viewer, "load_slide_deck", load)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/documents/slide-preview",
            params={
                "source": source,
                "file_id": "899fc198-e411-428f-bac2-a3a21470e851",
                "kb_id": kb_id,
                "document_id": "doc",
            },
        )
    assert response.status_code == 200
    assert response.content == b"%PDF-cached-slides"
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["cache-control"] == "private, no-store"
    assert 'filename="Banking.pdf"' in response.headers["content-disposition"]
    load.assert_awaited_once_with("test-tenant", "original", "a" * 64)
    (authorization if source == "attachment" else kb_authorization).assert_awaited_once()
    if source == "knowledge_base":
        assert kb_authorization.await_args.kwargs["management"] is True
        original_lookup.assert_awaited_once_with(kb_id=kb_id, document_id="doc")


@pytest.mark.parametrize(
    ("failure", "status", "code"),
    [
        (None, 409, "slide_preview_not_ready"),
        (ValueError("invalid archive"), 409, "slide_preview_unavailable"),
        (RuntimeError("private storage credentials"), 503, "slide_preview_storage_unavailable"),
        (HTTPException(403, "Forbidden"), 403, None),
    ],
)
async def test_slide_preview_reports_safe_errors_and_never_reads_denied_files(monkeypatch, failure, status, code):
    app = _viewer_app()
    app.dependency_overrides[get_current_user] = _auth_user
    authorization = AsyncMock(
        return_value={"original_name": "Banking.pptx", "s3_key": "original", "content_hash": "a" * 64}
    )
    load = AsyncMock(return_value=None)
    if isinstance(failure, HTTPException):
        authorization.side_effect = failure
    elif failure is not None:
        load.side_effect = failure
    monkeypatch.setattr(document_viewer, "get_authorized_attachment_metadata", authorization)
    monkeypatch.setattr(document_viewer, "load_slide_deck", load)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/documents/slide-preview",
            params={"source": "attachment", "file_id": "899fc198-e411-428f-bac2-a3a21470e851"},
        )
    assert response.status_code == status
    if code is None:
        assert response.json() == {"detail": "Forbidden"}
        load.assert_not_awaited()
    else:
        assert response.json()["code"] == code
        assert "private storage credentials" not in response.text


async def test_corrupt_cached_slide_preview_returns_rebuild_guidance(monkeypatch):
    app = _viewer_app()
    app.dependency_overrides[get_current_user] = _auth_user
    monkeypatch.setattr(
        document_viewer,
        "get_authorized_attachment_metadata",
        AsyncMock(return_value={"original_name": "deck.pptx", "s3_key": "original", "content_hash": "a" * 64}),
    )
    download = AsyncMock(return_value=b"corrupt cached ZIP")
    monkeypatch.setattr(slide_deck, "get_s3_service", lambda _tenant: SimpleNamespace(download_bytes=download))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/documents/slide-preview",
            params={"source": "attachment", "file_id": "899fc198-e411-428f-bac2-a3a21470e851"},
        )

    assert response.status_code == 409
    assert response.json() == {
        "request_id": response.headers["X-Request-ID"],
        "code": "slide_preview_unavailable",
        "message": "The slide preview is invalid. Re-upload or rebuild this deck.",
        "details": None,
        "detail": "The slide preview is invalid. Re-upload or rebuild this deck.",
    }
    download.assert_awaited_once_with(slide_deck.asset_key("original", "a" * 64), max_bytes=slide_deck.MAX_DECK_BYTES)


def _viewer_app() -> FastAPI:
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(document_viewer.router)
    return app


def _auth_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|viewer-user"),
        email="viewer@example.com",
        tenant_name="test-tenant",
    )


def _patch_attachment_metadata(monkeypatch: pytest.MonkeyPatch, metadata: dict[str, Any]) -> None:
    async def _authorized_metadata(
        _file_id: str, _current_user: AuthenticatedPrincipal, *, artifact_id: str | None = None
    ) -> dict[str, Any]:
        return metadata

    monkeypatch.setattr(document_viewer, "get_authorized_attachment_metadata", _authorized_metadata)


async def test_attachment_document_viewer_returns_standard_payload(monkeypatch: pytest.MonkeyPatch):
    state: dict[str, Any] = {"content_calls": [], "metadata_calls": []}
    reference_message_id = RealTestDataFactory.create_unique_id("destination-message")
    metadata = {
        "original_name": "brief.pdf",
        "file_type": ".pdf",
        "file_size": 21,
        "uploaded_at": "2026-05-03T12:30:00Z",
        "agent_id": "agent-1",
        "content_preview_truncated": False,
    }

    async def _get_attachment_content(file_id: str, tenant: str | None = None, **_kwargs):
        state["content_calls"].append({"file_id": file_id, "tenant": tenant})
        return {
            "metadata": {**metadata, "content_preview_truncated": True},
            "content": {"text": "attachment text", "summary": "attachment summary"},
        }

    async def _authorized_metadata(
        file_id: str,
        current_user: AuthenticatedPrincipal,
        *,
        artifact_id: str | None = None,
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
    assert payload.model_dump(exclude_none=True) == {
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
    async def _authorized_metadata(
        _file_id: str, _current_user: AuthenticatedPrincipal, *, artifact_id: str | None = None
    ) -> dict[str, Any]:
        raise AssertionError("attachment metadata lookup should not run for padded file_id")

    monkeypatch.setattr(document_viewer, "get_authorized_attachment_metadata", _authorized_metadata)

    with pytest.raises(ApiError) as exc_info:
        await document_viewer.get_attachment_document_view(current_user=_auth_user(), file_id=" file-1 ")

    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "document_query_invalid"
    assert exc_info.value.message == "file_id cannot include leading or trailing whitespace"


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

    assert payload.content == ""
    assert payload.processing_status == "unavailable"
    assert payload.processing_error_code == "parse_failed"
    assert payload.processing_error == "Text extraction failed"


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
    monkeypatch.setattr(document_viewer, "get_active_agent_catalog_entry", _get_agent_by_id)

    with pytest.raises(ApiError) as exc_info:
        await document_viewer.get_attachment_document_view(
            current_user=_auth_user(),
            file_id="file-1",
            agent_id=" agent-1 ",
        )

    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "document_query_invalid"
    assert exc_info.value.message == "agent_id cannot include leading or trailing whitespace"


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

    assert "summary" in payload.model_fields_set
    assert payload.summary is None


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
    monkeypatch.setattr(document_viewer, "get_active_agent_catalog_entry", _get_agent_by_id)
    monkeypatch.setattr(document_viewer, "get_attachment_content", _get_attachment_content)

    with pytest.raises(ApiError) as exc_info:
        await document_viewer.get_attachment_document_view(
            current_user=_auth_user(),
            file_id="file-1",
            agent_id="agent-1",
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "attachment_agent_mismatch"
    assert exc_info.value.message == "Attachment belongs to different agent"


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
    monkeypatch.setattr(document_viewer, "get_active_agent_catalog_entry", _get_agent_by_id)
    monkeypatch.setattr(document_viewer, "get_attachment_content", _get_attachment_content)

    payload = await document_viewer.get_attachment_document_view(
        current_user=_auth_user(),
        file_id="file-1",
        agent_id="MainAgent",
    )

    assert payload.filename == "brief.pdf"
    assert payload.content == "attachment text"


async def test_canonical_document_viewer_route_dispatches_to_attachment_viewer(
    app_dependency_overrides, monkeypatch: pytest.MonkeyPatch
):
    from agentflow_core.app.asgi import app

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

    app_dependency_overrides[get_current_user] = _current_user
    _patch_attachment_metadata(monkeypatch, metadata)
    monkeypatch.setattr(document_viewer, "get_attachment_content", _get_attachment_content)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/api/v1/documents/viewer",
            params={"source": "attachment", "file_id": "file-1"},
        )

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


@pytest.mark.parametrize(
    ("extension", "source"),
    [
        ("json", '{"title":"Café, Québec & 東京", "ratio":0.75}\n'),
        ("html", "<h1>Québec &amp; 東京</h1><p><strong>Ready</strong></p>\n"),
        ("csv", "Case,Value,Value\nBase,001,0\nNotes,with,commas,extra\n"),
        ("html", "<p>" + "é" * 100_001 + "</p>"),
    ],
    ids=["json-source", "html-source", "ragged-csv-source", "bounded-html"],
)
async def test_attachment_code_preview_preserves_bounded_original_source(monkeypatch, tmp_path, extension, source):
    from agentflow_core.attachments import ingestion
    from agentflow_core.attachments.parsers import MAX_TEXT_LENGTH

    file_id = "2f8802d5-20a4-462e-b65f-63c906b04a3c"
    metadata = {
        "file_id": file_id,
        "original_name": f"Evidence.{extension}",
        "file_type": f".{extension}",
        "file_size": len(source.encode()),
        "uploaded_at": "2026-10-18T00:23:00+00:00",
        "s3_key": f"attachments/{file_id}.{extension}",
        "summary": "Supplied evidence",
    }
    reads = []

    class Store:
        async def download_file(self, key, *, return_content=False):
            reads.append(key)
            assert return_content is False, "Preview must use the streaming temporary-file path"
            path = tmp_path / f"internal-parser-name.{extension}"
            path.write_text(source)
            return str(path)

    _patch_attachment_metadata(monkeypatch, metadata)
    monkeypatch.setattr(ingestion, "get_s3_service", lambda _tenant: Store())
    payload = await document_viewer.get_attachment_document_view(current_user=_auth_user(), file_id=file_id)

    assert payload.content == (
        source if len(source) <= MAX_TEXT_LENGTH else source[:MAX_TEXT_LENGTH] + "\n[... content truncated ...]"
    )
    assert payload.content_preview_truncated is (len(source) > MAX_TEXT_LENGTH)
    assert payload.filename == f"Evidence.{extension}"
    assert reads == [metadata["s3_key"]]
