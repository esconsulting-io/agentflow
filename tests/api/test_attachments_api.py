#!/usr/bin/env python3
"""Deterministic ASGI coverage for agent-scoped attachment endpoints."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy.exc import OperationalError

from app.asgi import app
from app.endpoints import attachments as attachments_endpoints, document_viewer as document_viewer_endpoints
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.models.agent_models import AgentConfig
import framework.services.agent_catalog_service as catalog_service
import framework.services.s3_service as s3_service_module
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.api, pytest.mark.asyncio]

AGENT_ID = "agent-1"


@pytest.fixture
async def api_client() -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.fixture
def attachments_harness(monkeypatch):
    state: dict[str, Any] = {
        "known_agents": {AGENT_ID},
        "agent_db_ids": {},
        "ingest_result": {
            "metadata": {
                "file_id": "file-1",
                "original_name": "notes.txt",
                "file_type": ".txt",
                "file_size": 12,
                "estimated_tokens": 3,
                "summary": "Short summary",
                "uploaded_at": "2026-04-10T12:00:00Z",
            }
        },
        "ingest_calls": [],
        "search_results": [],
        "search_calls": [],
        "count_calls": [],
        "attachment_contents": {},
        "attachment_metadata": {},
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
            user_id=canonical_test_user_id("auth0|attachments-test-user"),
            email="attachments.tester@example.com",
            tenant_name="test-tenant",
            name="Attachment Tester",
        )

    async def _get_agent_by_id(agent_id: str, *, session=None):
        if agent_id not in state["known_agents"]:
            raise HTTPException(status_code=404, detail=f"Agent with ID '{agent_id}' not found")
        db_agent_id = state["agent_db_ids"].get(agent_id)
        state["last_agent_metadata_id"] = db_agent_id or agent_id
        return SimpleNamespace(name=f"Agent {agent_id}", _db_agent_id=db_agent_id)

    async def _get_conversation(conversation_id: str):
        if conversation_id != "convo-1":
            return None
        return SimpleNamespace(id=conversation_id, agent_id=state.get("last_agent_metadata_id", AGENT_ID))

    async def _ingest_file(
        file_path: str,
        original_filename: str,
        agent_id: str,
        conversation_id: str,
        tenant: str,
        uploaded_by_user_id: str | None = None,
    ) -> dict[str, Any]:
        state["ingest_calls"].append(
            {
                "file_path": file_path,
                "original_filename": original_filename,
                "agent_id": agent_id,
                "conversation_id": conversation_id,
                "tenant": tenant,
                "uploaded_by_user_id": uploaded_by_user_id,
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
        agent_id: str,
        viewer_user_id: str | None,
        tenant: str,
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
        return state["attachment_contents"].get(file_id)

    async def _get_authorized_attachment_metadata(
        file_id: str,
        _current_user: AuthenticatedPrincipal,
        *,
        artifact_id: str | None = None,
    ) -> dict[str, Any]:
        metadata = state["attachment_metadata"].get(file_id)
        if metadata is None and file_id in state["attachment_contents"]:
            metadata = state["attachment_contents"][file_id]["metadata"]
        if metadata is None:
            raise HTTPException(status_code=404, detail=f"Attachment not found: {file_id}")
        return metadata

    async def _delete_attachment(file_id: str, tenant: str | None = None) -> bool:
        state["delete_calls"].append({"file_id": file_id, "tenant": tenant})
        return bool(state["delete_success_map"].get(file_id, state["delete_success_default"]))

    async def _allow_conversation_access(_conversation_id: str, _user_id: str, *, session=None) -> None:
        return None

    async def _allow_upload_access(_conversation_id: str, _user_id: str) -> None:
        return None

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
    monkeypatch.setattr(attachments_endpoints, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(attachments_endpoints, "get_active_agent_catalog_entry", _get_agent_by_id)
    monkeypatch.setattr(attachments_endpoints.ConversationService, "get_conversation", _get_conversation)
    monkeypatch.setattr(attachments_endpoints, "ingest_file", _ingest_file)
    monkeypatch.setattr(attachments_endpoints, "search_attachment_files", _search_attachment_files)
    monkeypatch.setattr(attachments_endpoints, "count_attachment_files", _count_attachment_files)
    monkeypatch.setattr(attachments_endpoints, "get_attachment_content", _get_attachment_content)
    monkeypatch.setattr(
        attachments_endpoints, "get_authorized_attachment_metadata", _get_authorized_attachment_metadata
    )
    monkeypatch.setattr(attachments_endpoints, "delete_attachment", _delete_attachment)
    monkeypatch.setattr(attachments_endpoints, "require_conversation_access", _allow_conversation_access)
    monkeypatch.setattr(attachments_endpoints, "require_attachment_upload_access", _allow_upload_access)
    monkeypatch.setattr(attachments_endpoints, "get_deletable_attachment_metadata", _get_authorized_attachment_metadata)
    monkeypatch.setattr(attachments_endpoints, "is_tenant_admin_principal", _is_tenant_admin_principal)
    monkeypatch.setattr(document_viewer_endpoints, "get_active_agent_catalog_entry", _get_agent_by_id)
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


async def test_upload_attachment_success(api_client: AsyncClient, attachments_harness):
    response = await api_client.post(
        f"/api/v1/agents/{AGENT_ID}/attachments",
        files={"file": ("notes.txt", b"hello world", "text/plain")},
        data={"conversation_id": "convo-1"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["file_id"] == "file-1"
    assert payload["original_name"] == "notes.txt"
    assert payload["file_type"] == ".txt"

    assert len(attachments_harness["ingest_calls"]) == 1
    call = attachments_harness["ingest_calls"][0]
    assert call["agent_id"] == AGENT_ID
    assert call["conversation_id"] == "convo-1"
    assert call["tenant"] == "test-tenant"
    assert call["uploaded_by_user_id"] == canonical_test_user_id("auth0|attachments-test-user")


async def test_upload_attachment_accepts_xls(api_client: AsyncClient, attachments_harness):
    attachments_harness["ingest_result"]["metadata"].update(
        {
            "original_name": "legacy.xls",
            "file_type": ".xls",
        }
    )

    response = await api_client.post(
        f"/api/v1/agents/{AGENT_ID}/attachments",
        files={"file": ("legacy.xls", b"legacy workbook", "application/vnd.ms-excel")},
        data={"conversation_id": "convo-1"},
    )

    assert response.status_code == 200
    assert response.json()["file_type"] == ".xls"
    assert attachments_harness["ingest_calls"][0]["original_filename"] == "legacy.xls"


async def test_upload_attachment_rejects_padded_conversation_id(api_client: AsyncClient, attachments_harness):
    response = await api_client.post(
        f"/api/v1/agents/{AGENT_ID}/attachments",
        files={"file": ("notes.txt", b"hello world", "text/plain")},
        data={"conversation_id": "  convo-1  "},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "conversation_id cannot include leading or trailing whitespace"
    assert attachments_harness["ingest_calls"] == []


async def test_upload_attachment_stores_resolved_agent_id(api_client: AsyncClient, attachments_harness):
    attachments_harness["known_agents"].add("MainAgent")
    attachments_harness["agent_db_ids"]["MainAgent"] = "agent-db-id"

    response = await api_client.post(
        "/api/v1/agents/MainAgent/attachments",
        files={"file": ("notes.txt", b"hello world", "text/plain")},
        data={"conversation_id": "convo-1"},
    )

    assert response.status_code == 200
    assert attachments_harness["ingest_calls"][0]["agent_id"] == "agent-db-id"


async def test_upload_attachment_rejects_unsupported_extensions(api_client: AsyncClient, attachments_harness):
    response = await api_client.post(
        f"/api/v1/agents/{AGENT_ID}/attachments",
        files={"file": ("payload.exe", b"MZ", "application/octet-stream")},
        data={"conversation_id": "convo-1"},
    )

    assert response.status_code == 400
    assert "Unsupported file type" in response.json()["detail"]


async def test_upload_attachment_rejects_path_like_filename(api_client: AsyncClient, attachments_harness):
    response = await api_client.post(
        f"/api/v1/agents/{AGENT_ID}/attachments",
        files={"file": ("../notes.txt", b"hello", "text/plain")},
        data={"conversation_id": "convo-1"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Filename contains invalid characters"


async def test_upload_attachment_requires_non_empty_conversation_id(api_client: AsyncClient, attachments_harness):
    response = await api_client.post(
        f"/api/v1/agents/{AGENT_ID}/attachments",
        files={"file": ("notes.txt", b"hello", "text/plain")},
        data={"conversation_id": "   "},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "conversation_id cannot be empty"


async def test_upload_attachment_returns_404_for_missing_agent(api_client: AsyncClient, attachments_harness):
    response = await api_client.post(
        "/api/v1/agents/missing-agent/attachments",
        files={"file": ("notes.txt", b"hello", "text/plain")},
        data={"conversation_id": "convo-1"},
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Agent with ID 'missing-agent' not found"


async def test_list_attachments_returns_query_context(api_client: AsyncClient, attachments_harness):
    attachments_harness["search_results"] = [
        {
            "file_id": "file-list-1",
            "original_name": "alpha.txt",
            "file_type": ".txt",
            "file_size": 10,
            "estimated_tokens": 2,
            "summary": "alpha",
            "uploaded_at": "2026-04-10T10:00:00Z",
        }
    ]

    response = await api_client.get(
        f"/api/v1/agents/{AGENT_ID}/attachments",
        params={
            "conversation_id": "conv-a",
            "file_type": ".txt",
            "file_types": [".txt", ".pdf"],
            "query": "alpha",
            "size_category": "small",
            "limit": 5,
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["total_count"] == 1
    assert payload["attachments"][0]["file_id"] == "file-list-1"
    assert payload["query_params"]["agent_id"] == AGENT_ID
    assert payload["query_params"]["conversation_id"] == "conv-a"

    assert attachments_harness["search_calls"] == [
        {
            "query": "alpha",
            "file_type": ".txt",
            "file_types": [".txt", ".pdf"],
            "size_category": "small",
            "conversation_id": "conv-a",
            "agent_id": AGENT_ID,
            "limit": 5,
            "offset": 0,
            "viewer_user_id": canonical_test_user_id("auth0|attachments-test-user"),
            "tenant": "test-tenant",
        }
    ]


async def test_list_attachments_rejects_unknown_size_category(api_client: AsyncClient, attachments_harness):
    response = await api_client.get(
        f"/api/v1/agents/{AGENT_ID}/attachments",
        params={"size_category": "huge"},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "size_category must be one of: small, medium, large"


@pytest.mark.parametrize(
    "params",
    [{"size_category": "bogus"}, {"conversation_id": "  convo-1  "}],
    ids=["size-category", "padded-conversation-id"],
)
async def test_list_attachments_reports_unknown_agent_before_invalid_query(
    api_client: AsyncClient, attachments_harness, params
):
    response = await api_client.get("/api/v1/agents/missing-agent/attachments", params=params)

    assert response.status_code == 404
    assert response.json()["detail"] == "Agent with ID 'missing-agent' not found"
    assert attachments_harness["search_calls"] == []


async def test_list_attachments_returns_500_for_invalid_metadata(api_client: AsyncClient, attachments_harness):
    attachments_harness["search_results"] = [{"file_id": "missing-fields"}]

    response = await api_client.get(f"/api/v1/agents/{AGENT_ID}/attachments")

    assert response.status_code == 500
    assert response.json()["detail"] == "Invalid attachment metadata in storage"


async def test_get_attachment_details_truncates_preview(api_client: AsyncClient, attachments_harness):
    long_text = "x" * 600
    attachments_harness["attachment_contents"]["file-details"] = {
        "metadata": {
            "file_id": "file-details",
            "agent_id": AGENT_ID,
            "original_name": "details.pptx",
            "file_type": ".pptx",
            "file_size": 600,
            "conversation_id": "conv-1",
            "uploaded_at": "2026-04-10T09:00:00Z",
            "estimated_tokens": 120,
        },
        "content": {
            "summary": "detail-summary",
            "text": long_text,
            "structured": {"source": "unit-test"},
        },
    }

    content_metadata = attachments_harness["attachment_contents"]["file-details"]["metadata"]
    content_metadata["content_preview_truncated"] = True
    attachments_harness["attachment_metadata"]["file-details"] = {
        **content_metadata,
        "content_preview_truncated": False,
    }

    response = await api_client.get(f"/api/v1/agents/{AGENT_ID}/attachments/file-details")

    assert response.status_code == 200
    payload = response.json()
    assert payload["metadata"]["file_id"] == "file-details"
    assert payload["content"]["full_text_length"] == 600
    assert payload["content"]["text_preview"].endswith("...")
    assert len(payload["content"]["text_preview"]) == 503

    assert payload["metadata"]["content_preview_truncated"] is True


async def test_get_attachment_details_blocks_cross_agent_access(api_client: AsyncClient, attachments_harness):
    attachments_harness["attachment_contents"]["file-foreign"] = {
        "metadata": {
            "file_id": "file-foreign",
            "agent_id": "agent-other",
            "original_name": "foreign.txt",
            "file_type": ".txt",
            "file_size": 10,
            "conversation_id": "conv-x",
            "uploaded_at": "2026-04-10T09:00:00Z",
            "estimated_tokens": 2,
        },
        "content": {"summary": "s", "text": "foreign", "structured": None},
    }

    response = await api_client.get(f"/api/v1/agents/{AGENT_ID}/attachments/file-foreign")

    assert response.status_code == 403
    assert response.json()["detail"] == "Attachment belongs to different agent"


async def test_delete_attachment_success(api_client: AsyncClient, attachments_harness):
    attachments_harness["attachment_metadata"]["file-delete"] = {
        "file_id": "file-delete",
        "agent_id": AGENT_ID,
        "original_name": "delete.txt",
        "file_type": ".txt",
        "file_size": 9,
        "conversation_id": "conv-1",
        "uploaded_at": "2026-04-10T09:00:00Z",
        "estimated_tokens": 1,
    }

    response = await api_client.delete(f"/api/v1/agents/{AGENT_ID}/attachments/file-delete")

    assert response.status_code == 200
    assert response.json()["message"] == "Attachment file-delete deleted successfully"
    assert attachments_harness["delete_calls"] == [{"file_id": "file-delete", "tenant": "test-tenant"}]


async def test_get_attachment_content_formats_file_type(api_client: AsyncClient, attachments_harness):
    attachments_harness["attachment_contents"]["file-content"] = {
        "metadata": {
            "file_id": "file-content",
            "agent_id": AGENT_ID,
            "original_name": "report.pdf",
            "file_type": ".pdf",
            "file_size": 20,
            "conversation_id": "conv-2",
            "uploaded_at": "2026-04-10T09:00:00Z",
            "estimated_tokens": 5,
        },
        "content": {"summary": "pdf-summary", "text": "full text"},
    }

    response = await api_client.get(f"/api/v1/agents/{AGENT_ID}/attachments/file-content/content")

    assert response.status_code == 200
    payload = response.json()
    assert payload["filename"] == "report.pdf"
    assert payload["file_type"] == "pdf"
    assert payload["content"] == "full text"


async def test_download_attachment_streams_s3_bytes(api_client: AsyncClient, attachments_harness):
    attachments_harness["attachment_metadata"]["file-download"] = {
        "file_id": "file-download",
        "agent_id": AGENT_ID,
        "original_name": "download.txt",
        "file_type": ".txt",
        "file_size": 8,
        "uploaded_at": "2026-04-10T09:00:00Z",
        "s3_key": "attachments/download.txt",
    }
    attachments_harness["download_map"]["attachments/download.txt"] = b"payload"

    response = await api_client.get(f"/api/v1/agents/{AGENT_ID}/attachments/file-download/download")

    assert response.status_code == 200
    assert response.content == b"payload"
    assert response.headers["content-type"].startswith("text/plain")
    assert 'inline; filename="download.txt"' in response.headers["content-disposition"]
    assert attachments_harness["s3_service_tenants"] == ["test-tenant"]
    assert attachments_harness["download_calls"] == [{"key": "attachments/download.txt", "return_content": True}]


async def test_inline_content_disposition_sanitizes_uploaded_filename():
    from app.endpoints.download_headers import content_disposition

    header = content_disposition('bad"\r\nX-Evil: 1/../résumé.txt', disposition="inline")

    assert "\r" not in header
    assert "\n" not in header
    assert "filename*=UTF-8''" in header
    assert "/" not in header
    assert header.startswith("inline;")


async def test_download_attachment_uses_resolved_agent_id(api_client: AsyncClient, attachments_harness):
    attachments_harness["known_agents"].add("MainAgent")
    attachments_harness["agent_db_ids"]["MainAgent"] = "agent-db-id"
    attachments_harness["attachment_metadata"]["file-download"] = {
        "file_id": "file-download",
        "agent_id": "agent-db-id",
        "original_name": "download.txt",
        "file_type": ".txt",
        "file_size": 8,
        "uploaded_at": "2026-04-10T09:00:00Z",
        "s3_key": "attachments/download.txt",
    }
    attachments_harness["download_map"]["attachments/download.txt"] = b"payload"

    response = await api_client.get("/api/v1/agents/MainAgent/attachments/file-download/download")

    assert response.status_code == 200
    assert response.content == b"payload"


async def test_download_attachment_requires_s3_key(api_client: AsyncClient, attachments_harness):
    attachments_harness["attachment_metadata"]["file-no-key"] = {
        "file_id": "file-no-key",
        "agent_id": AGENT_ID,
        "original_name": "missing.txt",
        "file_type": ".txt",
        "file_size": 1,
        "uploaded_at": "2026-04-10T09:00:00Z",
        "s3_key": "",
    }

    response = await api_client.get(f"/api/v1/agents/{AGENT_ID}/attachments/file-no-key/download")

    assert response.status_code == 404
    assert response.json()["detail"] == "Attachment file-no-key has no S3 key"


def _unregistered_system_agent(agent_id: str, **_kwargs) -> AgentConfig:
    return AgentConfig(id=agent_id, name="UnregisteredSystemAgent", is_system_agent=True, is_active=True)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", ""),
        ("GET", "/file-1"),
        ("DELETE", "/file-1"),
        ("GET", "/file-1/download"),
    ],
    ids=["list", "detail", "delete", "download"],
)
@pytest.mark.parametrize(
    ("get_agent", "detail"),
    [
        (
            AsyncMock(side_effect=OperationalError("SELECT agents", {}, ConnectionResetError("reset"))),
            "Agent registry could not load the requested agent.",
        ),
        (AsyncMock(side_effect=_unregistered_system_agent), "Agent registry could not build the requested agent."),
    ],
    ids=["database-error", "missing-implementation"],
)
async def test_agent_lookup_failures_stay_registry_unavailable(
    attachments_harness, monkeypatch, method, path, get_agent, detail
):
    """The metadata lookup keeps the 503 the registry lookup gave these routes."""

    @asynccontextmanager
    async def lease():
        yield SimpleNamespace(connection=AsyncMock())

    catalog_db = SimpleNamespace(async_session_factory=lease, get_agent=get_agent)
    monkeypatch.setattr(catalog_service, "get_database", AsyncMock(return_value=catalog_db))
    monkeypatch.setattr(
        attachments_endpoints, "get_active_agent_catalog_entry", catalog_service.get_active_agent_catalog_entry
    )

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.request(method, f"/api/v1/agents/{AGENT_ID}/attachments{path}")

    assert response.status_code == 503
    assert response.json()["detail"] == detail
    assert attachments_harness["search_calls"] == []
