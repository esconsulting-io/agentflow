#!/usr/bin/env python3
"""Deterministic ASGI coverage for universal attachment endpoints."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
import pytest

from app.asgi import app
from app.endpoints import (
    attachment_access as attachment_access_endpoints,
    attachments as attachments_endpoints,
    document_viewer as document_viewer_endpoints,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
import framework.services.s3_service as s3_service_module
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.api, pytest.mark.asyncio]


@pytest.fixture
async def api_client() -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.fixture
def universal_attachments_harness(monkeypatch):
    state: dict[str, Any] = {
        "valid_conversations": {"conv-1"},
        "verify_calls": [],
        "ingest_result": {
            "metadata": {
                "file_id": "universal-file-1",
                "original_name": "universal.txt",
                "file_type": ".txt",
                "file_size": 15,
                "estimated_tokens": 4,
                "summary": "universal summary",
                "uploaded_at": "2026-04-10T12:00:00Z",
            }
        },
        "ingest_calls": [],
        "search_results": [],
        "search_calls": [],
        "count_calls": [],
        "attachment_contents": {},
        "attachment_metadata": {},
        "authorized_metadata_calls": [],
        "content_calls": [],
        "upload_access_calls": [],
        "delete_success_default": True,
        "delete_success_map": {},
        "delete_calls": [],
        "download_map": {},
        "download_calls": [],
        "s3_service_tenants": [],
    }

    @asynccontextmanager
    async def session_scope():
        yield SimpleNamespace(connection=AsyncMock())

    monkeypatch.setattr(
        attachments_endpoints,
        "get_database",
        AsyncMock(return_value=SimpleNamespace(async_session_factory=session_scope)),
    )

    previous_user_override = app.dependency_overrides.get(get_current_user)

    async def _current_user() -> AuthenticatedPrincipal:
        return authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|universal-attachments-test-user"),
            email="universal.attachments.tester@example.com",
            tenant_name="test-tenant",
            name="Universal Attachment Tester",
        )

    async def _require_conversation_access(conversation_id: str, user_id: str, *, session=None) -> None:
        state["verify_calls"].append(conversation_id)
        if conversation_id not in state["valid_conversations"]:
            raise HTTPException(status_code=404, detail="Conversation not found")

    async def _require_attachment_upload_access(conversation_id: str, user_id: str) -> None:
        state["upload_access_calls"].append(conversation_id)
        if conversation_id not in state["valid_conversations"]:
            raise HTTPException(status_code=404, detail="Conversation not found")

    async def _ingest_file(
        file_path: str,
        original_filename: str,
        agent_id: str,
        conversation_id: str | None,
        tenant: str,
        uploaded_by_user_id: str | None = None,
        source: str | None = None,
    ) -> dict[str, Any]:
        state["ingest_calls"].append(
            {
                "file_path": file_path,
                "file_size": Path(file_path).stat().st_size,
                "original_filename": original_filename,
                "agent_id": agent_id,
                "conversation_id": conversation_id,
                "tenant": tenant,
                "uploaded_by_user_id": uploaded_by_user_id,
                "source": source,
            }
        )
        return dict(state["ingest_result"])

    async def _search_attachment_files(
        query: str,
        file_type: str,
        file_types: list[str] | None,
        size_category: str | None,
        conversation_id: str,
        agent_id: str,
        limit: int,
        tenant: str,
        offset: int,
        viewer_user_id: str | None,
        session=None,
    ) -> list[dict[str, Any]]:
        state["search_calls"].append(
            {
                "query": query,
                "file_type": file_type,
                "file_types": file_types,
                "size_category": size_category,
                "conversation_id": conversation_id,
                "agent_id": agent_id,
                "limit": limit,
                "offset": offset,
                "viewer_user_id": viewer_user_id,
                "tenant": tenant,
            }
        )
        return list(state["search_results"])

    async def _count_attachment_files(
        query: str,
        file_type: str,
        file_types: list[str] | None,
        size_category: str | None,
        conversation_id: str,
        agent_id: str | None = None,
        viewer_user_id: str | None = None,
        tenant: str | None = None,
        session=None,
    ) -> int:
        state["count_calls"].append(
            {
                "query": query,
                "file_type": file_type,
                "file_types": file_types,
                "size_category": size_category,
                "conversation_id": conversation_id,
                "agent_id": agent_id,
                "viewer_user_id": viewer_user_id,
                "tenant": tenant,
            }
        )
        return len(state["search_results"])

    async def _get_attachment_content(
        file_id: str,
        tenant: str | None = None,
        *,
        source_text: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        state["content_calls"].append({"file_id": file_id, "tenant": tenant, "metadata": metadata})
        return state["attachment_contents"].get(file_id)

    async def _get_authorized_attachment_metadata(
        file_id: str,
        _current_user: AuthenticatedPrincipal,
        *,
        artifact_id: str | None = None,
    ) -> dict[str, Any]:
        state["authorized_metadata_calls"].append(file_id)
        metadata = state["attachment_metadata"].get(file_id)
        if metadata is None and file_id in state["attachment_contents"]:
            metadata = state["attachment_contents"][file_id]["metadata"]
        if metadata is None:
            raise HTTPException(status_code=404, detail=f"Attachment not found: {file_id}")
        return metadata

    async def _delete_attachment(file_id: str, tenant: str | None = None) -> bool:
        state["delete_calls"].append({"file_id": file_id, "tenant": tenant})
        return bool(state["delete_success_map"].get(file_id, state["delete_success_default"]))

    async def _is_tenant_admin_principal(*_args, **_kwargs) -> bool:
        return False

    class _FakeS3Service:
        async def download_file(self, key: str, return_content: bool = False):
            state["download_calls"].append({"key": key, "return_content": return_content})
            return state["download_map"].get(key, b"")

    def _get_s3_service(tenant_name: str):
        state["s3_service_tenants"].append(tenant_name)
        return _FakeS3Service()

    app.dependency_overrides[get_current_user] = _current_user
    monkeypatch.setattr(attachments_endpoints, "require_conversation_access", _require_conversation_access)
    monkeypatch.setattr(attachments_endpoints, "require_attachment_upload_access", _require_attachment_upload_access)
    monkeypatch.setattr(attachments_endpoints, "ingest_file", _ingest_file)
    monkeypatch.setattr(attachments_endpoints, "search_attachment_files", _search_attachment_files)
    monkeypatch.setattr(attachments_endpoints, "count_attachment_files", _count_attachment_files)
    monkeypatch.setattr(attachments_endpoints, "get_attachment_content", _get_attachment_content)
    monkeypatch.setattr(
        attachments_endpoints, "get_authorized_attachment_metadata", _get_authorized_attachment_metadata
    )
    monkeypatch.setattr(attachments_endpoints, "get_deletable_attachment_metadata", _get_authorized_attachment_metadata)
    monkeypatch.setattr(attachments_endpoints, "delete_attachment", _delete_attachment)
    monkeypatch.setattr(attachments_endpoints, "is_tenant_admin_principal", _is_tenant_admin_principal)
    monkeypatch.setattr(document_viewer_endpoints, "get_attachment_content", _get_attachment_content)
    monkeypatch.setattr(
        document_viewer_endpoints,
        "get_authorized_attachment_metadata",
        _get_authorized_attachment_metadata,
    )
    monkeypatch.setattr(s3_service_module, "get_s3_service", _get_s3_service)
    monkeypatch.setattr("app.endpoints.attachments.get_s3_service", _get_s3_service)

    try:
        yield state
    finally:
        if previous_user_override is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = previous_user_override


@pytest.mark.parametrize(
    ("filename", "mime"), [("universal.txt", "text/plain"), ("review.mp4", "video/mp4"), ("captions.vtt", "text/vtt")]
)
async def test_upload_universal_attachment_without_conversation_id(
    api_client: AsyncClient, universal_attachments_harness, filename, mime
):
    response = await api_client.post(
        "/api/v1/attachments",
        files={"file": (filename, b"hello universal", mime)},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["file_id"] == "universal-file-1"

    assert len(universal_attachments_harness["ingest_calls"]) == 1
    call = universal_attachments_harness["ingest_calls"][0]
    assert call["original_filename"] == filename
    assert call["agent_id"] == "universal"
    assert call["conversation_id"] is None
    assert call["tenant"] == "test-tenant"
    assert call["uploaded_by_user_id"] == canonical_test_user_id("auth0|universal-attachments-test-user")
    assert universal_attachments_harness["upload_access_calls"] == []


async def test_attachment_policy_publishes_the_shared_limits(api_client: AsyncClient, universal_attachments_harness):
    response = await api_client.get("/api/v1/attachments/policy")

    assert response.status_code == 200
    assert response.json() == {
        "max_file_size_bytes": 100 * 1024 * 1024,
        "max_file_count": 25,
        "max_context_tokens_per_file": 50_000,
    }


@pytest.mark.parametrize("extra_byte", [0, 1])
async def test_upload_enforces_advertised_limit_through_multipart_middleware(
    api_client: AsyncClient, universal_attachments_harness, tmp_path, extra_byte: int
):
    policy = (await api_client.get("/api/v1/attachments/policy")).json()
    file_size = policy["max_file_size_bytes"] + extra_byte
    source = tmp_path / "boundary.txt"
    with source.open("wb") as handle:
        handle.truncate(file_size)
    with source.open("rb") as handle:
        response = await api_client.post("/api/v1/attachments", files={"file": (source.name, handle, "text/plain")})

    if extra_byte:
        assert response.status_code == 400
        assert response.json()["detail"] == "File too large: 100.0MB (max: 100MB)"
        assert universal_attachments_harness["ingest_calls"] == []
    else:
        assert response.status_code == 200
        assert response.json()["file_id"] == "universal-file-1"
        calls = universal_attachments_harness["ingest_calls"]
        assert len(calls) == 1
        assert calls[0]["file_size"] == 104_857_600
        assert not Path(calls[0]["file_path"]).exists()


async def test_upload_universal_attachment_returns_processing_state(
    api_client: AsyncClient, universal_attachments_harness
):
    universal_attachments_harness["ingest_result"]["metadata"].update(
        {
            "processing_status": "unavailable",
            "processing_error_code": "parse_failed",
            "processing_error": "We couldn't extract text from this file.",
        }
    )

    response = await api_client.post(
        "/api/v1/attachments",
        files={"file": ("large.txt", b"large original", "text/plain")},
    )

    assert response.status_code == 200
    assert response.json()["processing_status"] == "unavailable"
    assert response.json()["processing_error_code"] == "parse_failed"


async def test_get_universal_attachment_content_returns_processing_state(
    api_client: AsyncClient, universal_attachments_harness
):
    file_id = "unavailable-content"
    universal_attachments_harness["attachment_metadata"][file_id] = {
        "file_id": file_id,
        "original_name": "broken.txt",
        "file_type": ".txt",
        "file_size": 15,
        "uploaded_at": "2026-05-03T12:30:00Z",
        "processing_status": "unavailable",
        "processing_error_code": "parse_failed",
        "processing_error": "Text extraction failed",
    }
    universal_attachments_harness["attachment_contents"][file_id] = {
        "metadata": universal_attachments_harness["attachment_metadata"][file_id],
        "content": {"text": "", "summary": "Text extraction failed"},
    }

    response = await api_client.get(f"/api/v1/attachments/{file_id}/content")

    assert response.status_code == 200
    assert response.json()["content"] == ""
    assert response.json()["processing_status"] == "unavailable"
    assert response.json()["processing_error_code"] == "parse_failed"
    assert response.json()["processing_error"] == "Text extraction failed"


async def test_upload_universal_attachment_accepts_xls(api_client: AsyncClient, universal_attachments_harness):
    universal_attachments_harness["ingest_result"]["metadata"].update(
        {
            "original_name": "legacy.xls",
            "file_type": ".xls",
        }
    )

    response = await api_client.post(
        "/api/v1/attachments",
        files={"file": ("legacy.xls", b"legacy workbook", "application/vnd.ms-excel")},
    )

    assert response.status_code == 200
    assert response.json()["file_type"] == ".xls"
    assert universal_attachments_harness["ingest_calls"][0]["original_filename"] == "legacy.xls"


async def test_upload_universal_attachment_validates_known_conversation(
    api_client: AsyncClient, universal_attachments_harness
):
    response = await api_client.post(
        "/api/v1/attachments",
        files={"file": ("universal.txt", b"hello universal", "text/plain")},
        data={"conversation_id": "conv-1"},
    )

    assert response.status_code == 200
    assert universal_attachments_harness["upload_access_calls"] == ["conv-1"]


async def test_upload_universal_attachment_rejects_unknown_conversation(
    api_client: AsyncClient, universal_attachments_harness
):
    response = await api_client.post(
        "/api/v1/attachments",
        files={"file": ("universal.txt", b"hello universal", "text/plain")},
        data={"conversation_id": "missing-conversation"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "conversation_id not found: missing-conversation"


async def test_upload_universal_attachment_rejects_unsupported_file_type(
    api_client: AsyncClient, universal_attachments_harness
):
    response = await api_client.post(
        "/api/v1/attachments",
        files={"file": ("payload.exe", b"MZ", "application/octet-stream")},
    )

    assert response.status_code == 400
    assert "Unsupported file type: .exe." in response.json()["detail"]
    assert universal_attachments_harness["ingest_calls"] == []


@pytest.mark.parametrize(
    ("source", "filename", "media_type"),
    [
        ("chart_png", "chart.png", "image/png"),
        ("artifact_image", "map.png", "image/png"),
        ("artifact_image", "satellite.jpg", "image/jpeg"),
        ("artifact_image", "image.webp", "image/webp"),
    ],
)
async def test_browser_image_upload_preserves_provenance(
    api_client: AsyncClient, universal_attachments_harness, source, filename, media_type
):
    response = await api_client.post(
        "/api/v1/attachments",
        files={"file": (filename, b"\x89PNG\r\n\x1a\n", media_type)},
        data={"source": source, "conversation_id": "conv-1"},
    )

    assert response.status_code == 200
    call = universal_attachments_harness["ingest_calls"][0]
    assert call["source"] == source
    assert call["conversation_id"] == "conv-1"
    assert call["tenant"] == "test-tenant"


async def test_upload_universal_attachment_accepts_registered_artifact_export_source(
    api_client: AsyncClient, universal_attachments_harness
):
    response = await api_client.post(
        "/api/v1/attachments",
        files={"file": ("query.csv", b"id,name\n1,Acme\n", "text/csv")},
        data={"source": "warehouse_query_result_csv"},
    )

    assert response.status_code == 200
    assert universal_attachments_harness["ingest_calls"][0]["source"] == "warehouse_query_result_csv"


async def test_upload_universal_attachment_rejects_padded_registered_artifact_source(
    api_client: AsyncClient, universal_attachments_harness
):
    response = await api_client.post(
        "/api/v1/attachments",
        files={"file": ("query.csv", b"id,name\n1,Acme\n", "text/csv")},
        data={"source": " warehouse_query_result_csv"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "source cannot include leading or trailing whitespace"
    assert universal_attachments_harness["ingest_calls"] == []


@pytest.mark.parametrize("source", ["chart_png", "artifact_image"])
async def test_browser_image_upload_rejects_nonimage_before_ingestion(
    api_client: AsyncClient, universal_attachments_harness, source
):
    response = await api_client.post(
        "/api/v1/attachments",
        files={"file": ("chart.txt", b"not a png", "text/plain")},
        data={"source": source},
    )

    assert response.status_code == 400
    assert source in response.json()["detail"]
    assert universal_attachments_harness["ingest_calls"] == []


async def test_upload_universal_attachment_rejects_unknown_source(
    api_client: AsyncClient, universal_attachments_harness
):
    response = await api_client.post(
        "/api/v1/attachments",
        files={"file": ("doc.txt", b"hi", "text/plain")},
        data={"source": "made_up"},
    )

    assert response.status_code == 400
    assert "Unsupported source" in response.json()["detail"]


async def test_list_universal_attachments_returns_search_results(
    api_client: AsyncClient, universal_attachments_harness
):
    universal_attachments_harness["search_results"] = [
        {
            "file_id": "universal-file-list",
            "original_name": "alpha.txt",
            "file_type": ".txt",
            "file_size": 10,
            "estimated_tokens": 2,
            "summary": "alpha",
            "uploaded_at": "2026-04-10T11:00:00Z",
        }
    ]

    response = await api_client.get(
        "/api/v1/attachments",
        params={
            "conversation_id": "conv-1",
            "query": "alpha",
            "file_type": ".txt",
            "file_types": [".txt", ".pdf"],
            "size_category": "small",
            "limit": 7,
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["total_count"] == 1
    assert payload["attachments"][0]["file_id"] == "universal-file-list"
    assert payload["query_params"]["agent_id"] == "universal"

    assert universal_attachments_harness["search_calls"] == [
        {
            "query": "alpha",
            "file_type": ".txt",
            "file_types": [".txt", ".pdf"],
            "size_category": "small",
            "conversation_id": "conv-1",
            "agent_id": "",
            "limit": 7,
            "offset": 0,
            "viewer_user_id": canonical_test_user_id("auth0|universal-attachments-test-user"),
            "tenant": "test-tenant",
        }
    ]


async def test_list_universal_attachments_rejects_unknown_size_category(
    api_client: AsyncClient, universal_attachments_harness
):
    response = await api_client.get("/api/v1/attachments", params={"size_category": "huge"})

    assert response.status_code == 400
    assert response.json()["detail"] == "size_category must be one of: small, medium, large"


async def test_get_universal_attachment_details_returns_preview(api_client: AsyncClient, universal_attachments_harness):
    universal_attachments_harness["attachment_contents"]["universal-file-details"] = {
        "metadata": {
            "file_id": "universal-file-details",
            "original_name": "details.pptx",
            "file_type": ".pptx",
            "file_size": 42,
            "conversation_id": "conv-1",
            "uploaded_at": "2026-04-10T11:00:00Z",
            "estimated_tokens": 6,
        },
        "content": {
            "summary": "detail-summary",
            "text": "universal details body",
            "structured": {"source": "test"},
        },
    }

    content_metadata = universal_attachments_harness["attachment_contents"]["universal-file-details"]["metadata"]
    content_metadata["content_preview_truncated"] = True
    universal_attachments_harness["attachment_metadata"]["universal-file-details"] = {
        **content_metadata,
        "content_preview_truncated": False,
    }

    response = await api_client.get("/api/v1/attachments/universal-file-details")

    assert response.status_code == 200
    payload = response.json()
    assert payload["metadata"]["file_id"] == "universal-file-details"
    assert payload["content"]["summary"] == "detail-summary"
    assert payload["content"]["full_text_length"] == len("universal details body")

    assert payload["metadata"]["content_preview_truncated"] is True


async def test_get_universal_attachment_content_formats_file_type(
    api_client: AsyncClient, universal_attachments_harness
):
    universal_attachments_harness["attachment_contents"]["universal-file-content"] = {
        "metadata": {
            "file_id": "universal-file-content",
            "original_name": "report.pdf",
            "file_type": ".pdf",
            "file_size": 21,
            "conversation_id": "conv-1",
            "uploaded_at": "2026-04-10T11:00:00Z",
            "estimated_tokens": 4,
        },
        "content": {"summary": "pdf summary", "text": "pdf body"},
    }

    response = await api_client.get("/api/v1/attachments/universal-file-content/content")

    assert response.status_code == 200
    payload = response.json()
    assert payload["filename"] == "report.pdf"
    assert payload["file_type"] == "pdf"
    assert payload["content"] == "pdf body"


async def test_get_universal_attachment_excerpt_uses_persisted_bounded_metadata_without_s3(
    api_client: AsyncClient, universal_attachments_harness
):
    universal_attachments_harness["attachment_metadata"]["universal-file-excerpt"] = {
        "file_id": "universal-file-excerpt",
        "original_name": "pricing.pdf",
        "file_type": ".pdf",
        "file_size": 2048,
        "text_excerpt": "Enterprise plans include priority onboarding. " * 20,
        "text_excerpt_truncated": True,
    }

    response = await api_client.get("/api/v1/attachments/universal-file-excerpt/excerpt")

    assert response.status_code == 200
    payload = response.json()
    assert payload["filename"] == "pricing.pdf"
    assert payload["file_type"] == "pdf"
    assert payload["size"] == 2048
    assert len(payload["excerpt"]) <= 280
    assert payload["excerpt"].endswith("…")
    assert payload["truncated"] is True
    assert universal_attachments_harness["authorized_metadata_calls"] == ["universal-file-excerpt"]
    assert universal_attachments_harness["content_calls"] == []


async def test_get_universal_attachment_excerpt_does_not_parse_legacy_content_on_read(
    api_client: AsyncClient, universal_attachments_harness
):
    file_id = "legacy-file-excerpt"
    metadata = {
        "file_id": file_id,
        "original_name": "legacy.txt",
        "file_type": ".txt",
        "file_size": 500,
    }
    universal_attachments_harness["attachment_metadata"][file_id] = metadata
    universal_attachments_harness["attachment_contents"][file_id] = {
        "metadata": metadata,
        "content": {"summary": "legacy", "text": "word " * 100},
    }

    response = await api_client.get(f"/api/v1/attachments/{file_id}/excerpt")

    assert response.status_code == 200
    assert response.json() == {
        "filename": "legacy.txt",
        "file_type": "txt",
        "size": 500,
        "excerpt": "",
        "truncated": False,
    }
    assert universal_attachments_harness["content_calls"] == []


async def test_get_universal_attachment_excerpt_rejects_missing_attachment_before_content_read(
    api_client: AsyncClient, universal_attachments_harness
):
    response = await api_client.get("/api/v1/attachments/missing-file/excerpt")

    assert response.status_code == 404
    assert universal_attachments_harness["content_calls"] == []


async def test_get_universal_attachment_excerpt_crosses_real_conversation_authorization(
    api_client: AsyncClient, universal_attachments_harness, monkeypatch
):
    file_id = "11111111-1111-4111-8111-111111111111"
    metadata = {
        "file_id": file_id,
        "original_name": "security-review.docx",
        "file_type": ".docx",
        "file_size": 8192,
        "conversation_id": "conv-1",
        "text_excerpt": "The review found no critical issues.",
        "text_excerpt_truncated": False,
    }
    allow_conversation = True
    access_calls = []

    async def _get_attachment_metadata(requested_file_id: str, tenant: str | None = None):
        assert requested_file_id == file_id
        assert tenant == "test-tenant"
        return metadata

    async def _is_tenant_admin(_current_user, *, detail: str):  # noqa: ARG001
        return False

    async def _require_conversation_access(conversation_id: str, user_id: str, *, session=None):
        access_calls.append((conversation_id, user_id))
        if not allow_conversation:
            raise HTTPException(status_code=404, detail="Conversation not found")

    monkeypatch.setattr(
        attachments_endpoints,
        "get_authorized_attachment_metadata",
        attachment_access_endpoints.get_authorized_attachment_metadata,
    )
    monkeypatch.setattr(attachment_access_endpoints, "get_attachment_metadata", _get_attachment_metadata)
    monkeypatch.setattr(attachment_access_endpoints, "is_tenant_admin_principal", _is_tenant_admin)
    monkeypatch.setattr(attachment_access_endpoints, "require_conversation_access", _require_conversation_access)

    allowed_response = await api_client.get(f"/api/v1/attachments/{file_id}/excerpt")
    allow_conversation = False
    denied_response = await api_client.get(f"/api/v1/attachments/{file_id}/excerpt")

    assert allowed_response.status_code == 200
    assert allowed_response.json()["excerpt"] == "The review found no critical issues."
    assert denied_response.status_code == 404
    assert len(access_calls) == 2
    assert universal_attachments_harness["content_calls"] == []


async def test_universal_attachment_delete_success(api_client: AsyncClient, universal_attachments_harness):
    universal_attachments_harness["attachment_contents"]["universal-file-delete"] = {
        "metadata": {
            "file_id": "universal-file-delete",
            "original_name": "delete.txt",
            "file_type": ".txt",
            "file_size": 8,
            "conversation_id": "conv-1",
            "uploaded_at": "2026-04-10T11:00:00Z",
            "estimated_tokens": 2,
        },
        "content": {"summary": "s", "text": "delete"},
    }

    response = await api_client.delete("/api/v1/attachments/universal-file-delete")

    assert response.status_code == 200
    assert response.json()["message"] == "Attachment universal-file-delete deleted successfully"
    assert universal_attachments_harness["delete_calls"] == [
        {"file_id": "universal-file-delete", "tenant": "test-tenant"}
    ]


async def test_universal_attachment_delete_returns_404_for_missing_file(
    api_client: AsyncClient, universal_attachments_harness
):
    response = await api_client.delete("/api/v1/attachments/universal-file-missing")

    assert response.status_code == 404
    assert response.json()["detail"] == "Attachment not found: universal-file-missing"


async def test_download_universal_attachment_streams_bytes(api_client: AsyncClient, universal_attachments_harness):
    universal_attachments_harness["attachment_metadata"]["universal-file-download"] = {
        "file_id": "universal-file-download",
        "original_name": "download.txt",
        "file_type": ".txt",
        "file_size": 8,
        "uploaded_at": "2026-04-10T11:00:00Z",
        "s3_key": "attachments/universal/download.txt",
    }
    universal_attachments_harness["download_map"]["attachments/universal/download.txt"] = b"universal-bytes"

    response = await api_client.get("/api/v1/attachments/universal-file-download/download")

    assert response.status_code == 200
    assert response.content == b"universal-bytes"
    assert response.headers["content-type"].startswith("text/plain")
    assert 'inline; filename="download.txt"' in response.headers["content-disposition"]
    assert universal_attachments_harness["s3_service_tenants"] == ["test-tenant"]


async def test_download_universal_attachment_requires_s3_key(api_client: AsyncClient, universal_attachments_harness):
    universal_attachments_harness["attachment_metadata"]["universal-no-key"] = {
        "file_id": "universal-no-key",
        "original_name": "missing.txt",
        "file_type": ".txt",
        "file_size": 2,
        "uploaded_at": "2026-04-10T11:00:00Z",
        "s3_key": "",
    }

    response = await api_client.get("/api/v1/attachments/universal-no-key/download")

    assert response.status_code == 404
    assert response.json()["detail"] == "Attachment universal-no-key has no S3 key"


@pytest.mark.parametrize("route", ["metadata", "content", "viewer"])
async def test_artifact_document_reads_authorize_before_loading_content(
    api_client: AsyncClient, universal_attachments_harness, monkeypatch, route: str
):
    """Allow replayed artifact files, rejecting forged references before reading content."""
    file_id = "11111111-1111-4111-8111-111111111111"
    metadata = {
        "file_id": file_id,
        "original_name": "Café, Québec & 東京.txt",
        "file_type": ".txt",
        "file_size": 42,
        "uploaded_at": "2026-04-10T12:00:00Z",
        "conversation_id": None,
        "metadata": {"conversation_id": "conv-1"},
        "s3_key": "private/key",
    }
    universal_attachments_harness["attachment_contents"][file_id] = {
        "metadata": metadata,
        "content": {"text": "Document contents", "summary": "Summary"},
    }
    artifact = SimpleNamespace(conversation_id="conv-1", content={"file": {"file_id": file_id}})

    async def get_metadata(requested_file_id, tenant):
        assert (requested_file_id, tenant) == (file_id, "test-tenant")
        return metadata

    async def get_artifact(artifact_id):
        assert artifact_id == "art_document"
        return artifact

    monkeypatch.setattr(attachment_access_endpoints, "get_attachment_metadata", get_metadata)
    monkeypatch.setattr(attachment_access_endpoints.ArtifactService, "get_artifact", get_artifact)

    async def require_access(conversation_id, user_id):
        assert user_id == canonical_test_user_id("auth0|universal-attachments-test-user")
        universal_attachments_harness["verify_calls"].append(conversation_id)
        assert conversation_id == "conv-1"

    monkeypatch.setattr(attachment_access_endpoints, "require_conversation_access", require_access)
    for endpoint_module in (attachments_endpoints, document_viewer_endpoints):
        monkeypatch.setattr(
            endpoint_module,
            "get_authorized_attachment_metadata",
            attachment_access_endpoints.get_authorized_attachment_metadata,
        )
    url = (
        f"/api/v1/documents/viewer?source=attachment&file_id={file_id}&artifact_id=art_document"
        if route == "viewer"
        else f"/api/v1/attachments/{file_id}/{route}?artifact_id=art_document"
    )
    response = await api_client.get(url)
    assert response.status_code == 200
    if route == "metadata":
        assert response.json() == {
            "file_id": file_id,
            "original_name": metadata["original_name"],
            "file_type": ".txt",
            "file_size": 42,
            "content_type": None,
        }
        assert universal_attachments_harness["content_calls"] == []
    else:
        assert response.json()["content"] == "Document contents"
        assert len(universal_attachments_harness["content_calls"]) == 1
    assert universal_attachments_harness["verify_calls"] == ["conv-1"]
    universal_attachments_harness["content_calls"].clear()
    artifact.content = {"file": {"file_id": "22222222-2222-4222-8222-222222222222"}}
    denied = await api_client.get(url)
    assert denied.status_code == 403
    assert denied.json()["detail"] == "Access denied"
    assert universal_attachments_harness["content_calls"] == []


async def test_inspection_upload_rejects_oversize_and_cleans_temporary_file(
    api_client: AsyncClient, universal_attachments_harness, monkeypatch, tmp_path
):
    temporary = tmp_path / "inspection-upload"
    temporary.mkdir()
    image = temporary / "large.png"
    image.write_bytes(b"x" * 5_000_001)

    async def write_upload(_file, _name):
        return str(temporary), str(image)

    monkeypatch.setattr(attachments_endpoints, "_write_upload_to_temp", write_upload)
    response = await api_client.post(
        "/api/v1/attachments",
        files={"file": ("large.png", b"pixels", "image/png")},
        data={"source": "artifact_image", "conversation_id": "conv-1"},
    )
    assert response.status_code == 413
    assert response.json()["code"] == "request_too_large"
    assert response.json()["detail"] == "Inspection images must not exceed 5 MB."
    assert universal_attachments_harness["ingest_calls"] == []
    assert not temporary.exists()
