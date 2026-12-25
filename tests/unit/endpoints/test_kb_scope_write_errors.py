"""Scope-write rejection is a safe wire response, with no post-failure work."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints.knowledge_bases import create_from_files, create_from_url, router, update
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.plugins.contracts import PluginProviderUnavailableError
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseOwnerError
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.asyncio]


@pytest.mark.parametrize(
    "seam,unavailable",
    [
        (seam, unavailable)
        for seam in (
            "file-save",
            "file-save-cleanup-fails",
            "url-save",
            "update",
        )
        for unavailable in (False, True)
    ]
    + [("file-parse-error", False)],
)
async def test_scope_write_errors_have_safe_http_responses(
    monkeypatch: pytest.MonkeyPatch, tmp_path, caplog, seam: str, unavailable: bool
) -> None:
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|kb-guard"), email="guard@example.test", tenant_name="scope_guard"
    )
    error = (
        PluginProviderUnavailableError("private-provider-token")
        if unavailable
        else KnowledgeBaseOwnerError("private-provider-token")
    )
    if seam == "file-parse-error":
        error = ValueError("Document parsing failed")
    failing_write = AsyncMock(side_effect=error)
    followup = AsyncMock(side_effect=AssertionError("No downstream work after rejected ownership"))
    kb_id = str(uuid.uuid4())
    kb = SimpleNamespace(
        id=kb_id,
        name="guard",
        description="before",
        source_type="file",
        source_config={},
        source_paths=[],
        _tenant="scope_guard",
        updated_at=None,
        created_at=datetime(2026, 11, 28),
        to_dict=Mock(),
        close=AsyncMock(),
    )
    for module in (create_from_files, create_from_url):
        monkeypatch.setattr(module, "validate_kb_config", AsyncMock())
        monkeypatch.setattr(module, "resolve_kb_embedding_model", AsyncMock())
    monkeypatch.setattr(create_from_url, "assert_url_fetch_allowed", AsyncMock(return_value="https://example.test"))
    monkeypatch.setattr(create_from_url, "create_kb_instance", Mock(return_value=kb))
    monkeypatch.setattr(create_from_files, "create_kb_instance", Mock(return_value=kb))
    # The file route writes the KB row (and its scope binding) before uploading; the URL route in its job transaction.
    monkeypatch.setattr(create_from_files, "insert_file_creation_row", failing_write)
    monkeypatch.setattr(create_from_files, "submit_file_creation_job", followup)
    monkeypatch.setattr(create_from_url, "submit_website_creation_job", failing_write)

    async def upload(*, kb_id, local_file_path, original_filename, expected_kb_created_at):
        return f"knowledge_bases/{kb_id}/{local_file_path.rsplit('/', 1)[-1]}"

    monkeypatch.setattr(create_from_files, "get_s3_service", lambda _tenant: SimpleNamespace(upload_kb_file=upload))
    (tmp_path / "source.txt").write_bytes(b"owned content")
    cleanup = AsyncMock(return_value=SimpleNamespace(verified=True))
    if seam == "file-save-cleanup-fails":
        cleanup.side_effect = RuntimeError("cleanup unavailable")
    monkeypatch.setattr(create_from_files, "delete_kb_resources_by_identity", cleanup)
    monkeypatch.setattr(
        create_from_files, "save_uploaded_files", AsyncMock(return_value=[str(tmp_path / "source.txt")])
    )
    monkeypatch.setattr(update, "get_authorized_kb_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(update, "build_kb_config_dict", lambda _kb: {})
    monkeypatch.setattr(update, "update_knowledge_base_row", failing_write)
    monkeypatch.setattr(update, "knowledge_base_detail", followup)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: principal
    method, path, kwargs = (
        "POST",
        "/knowledge-bases/from-url",
        {"data": {"name": "guard", "website_url": "https://example.test"}},
    )
    if seam in {"file-save", "file-save-cleanup-fails", "file-parse-error"}:
        path, kwargs = (
            "/knowledge-bases",
            {"data": {"name": "guard"}, "files": {"files": ("source.txt", b"owned content", "text/plain")}},
        )
    elif seam == "update":
        method, path, kwargs = "PATCH", f"/knowledge-bases/{kb_id}", {"json": {"description": "after"}}
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        response = await client.request(method, path, **kwargs)
    assert response.status_code == (500 if seam == "file-parse-error" else 503 if unavailable else 400)
    assert response.json() == (
        {
            "code": "knowledge_base_create_failed",
            "message": "Error creating knowledge base",
            "details": None,
            "request_id": "unknown",
            "detail": "Error creating knowledge base",
        }
        if seam == "file-parse-error"
        else {
            "code": "knowledge_base_scope_unavailable" if unavailable else "knowledge_base_scope_invalid",
            "message": "Knowledge-base ownership validation is temporarily unavailable."
            if unavailable
            else "Knowledge-base ownership scope is unavailable.",
            "details": None,
            "request_id": "unknown",
            "detail": "Knowledge-base ownership validation is temporarily unavailable."
            if unavailable
            else "Knowledge-base ownership scope is unavailable.",
        }
    )
    failing_write.assert_awaited_once()
    followup.assert_not_awaited()
    assert "private-provider-token" not in caplog.text
    if seam in {"file-save", "file-save-cleanup-fails", "file-parse-error"}:
        cleanup.assert_awaited_once()
