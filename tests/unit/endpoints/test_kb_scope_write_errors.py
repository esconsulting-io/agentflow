"""Scope-write rejection is a safe wire response, with no post-failure work."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from app.api_errors import ApiError, api_error_handler
from app.endpoints import kb_creation_operations as operations
from app.endpoints.knowledge_bases import create_from_files, create_from_url, router, update
from app.middleware.auth0_middleware import get_current_user
from framework.knowledge import creation
from framework.knowledge.scope_policy import KnowledgeBaseOwnerError
from framework.plugins.contracts import PluginProviderUnavailableError
from framework.services import s3_service
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.asyncio]


@pytest.mark.parametrize(
    "seam,unavailable",
    [
        (seam, unavailable)
        for seam in (
            "file-admission",
            "file-save",
            "file-save-cleanup-fails",
            "url-admission",
            "url-save",
            "retry",
            "update",
            "content",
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
        save_to_database=failing_write,
        remove_files=failing_write,
        to_dict=Mock(),
        get_stats=followup,
    )
    monkeypatch.setattr(
        creation,
        "creation_operations_enabled",
        lambda: seam not in {"url-save", "file-save", "file-save-cleanup-fails", "file-parse-error"},
    )
    monkeypatch.setattr(operations, "creation_operations_enabled", lambda: True)
    for module in (create_from_files, create_from_url):
        monkeypatch.setattr(module, "validate_kb_config", AsyncMock())
        monkeypatch.setattr(module, "validate_kb_embedding_model", AsyncMock())
    monkeypatch.setattr(create_from_url, "assert_url_fetch_allowed", AsyncMock(return_value="https://example.test"))
    monkeypatch.setattr(create_from_url, "create_kb_instance", Mock(return_value=kb))
    monkeypatch.setattr(create_from_files, "create_kb_instance", Mock(return_value=kb))
    monkeypatch.setattr(create_from_files, "process_and_index_kb", failing_write)
    cleanup = AsyncMock(return_value=SimpleNamespace(verified=True))
    if seam == "file-save-cleanup-fails":
        cleanup.side_effect = RuntimeError("cleanup unavailable")
    monkeypatch.setattr(create_from_files, "delete_kb_resources_by_identity", cleanup)
    monkeypatch.setattr(creation, "submit_operation", failing_write)
    monkeypatch.setattr(creation, "begin_operation_with_status", failing_write)
    monkeypatch.setattr(create_from_files, "_upload_durable_source_manifests", followup)
    staged = tmp_path / "staging" / "sources"
    staged.mkdir(parents=True)
    monkeypatch.setattr(
        create_from_files, "save_uploaded_files", AsyncMock(return_value=[str(tmp_path / "source.txt")])
    )
    monkeypatch.setattr(create_from_files, "_prepare_durable_source_manifests", Mock(return_value=(staged, [], [])))
    monkeypatch.setattr(
        s3_service, "get_s3_service", lambda _tenant: SimpleNamespace(validate_temporary_object_retention=AsyncMock())
    )
    monkeypatch.setattr(operations, "_require_operation_access", AsyncMock())
    monkeypatch.setattr(operations, "retry_operation", failing_write)
    monkeypatch.setattr(update, "get_authorized_kb_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(update, "knowledge_base_detail", followup)
    monkeypatch.setattr(update, "_reject_retained_source_update", AsyncMock())
    monkeypatch.setattr(update, "_resolve_remove_targets", AsyncMock(return_value=["source.txt"]))
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(router)
    app.include_router(operations.router)
    app.dependency_overrides[get_current_user] = lambda: principal
    method, path, kwargs = (
        "POST",
        "/knowledge-bases/from-url",
        {"data": {"name": "guard", "website_url": "https://example.test"}},
    )
    if seam in {"file-admission", "file-save", "file-save-cleanup-fails", "file-parse-error"}:
        path, kwargs = (
            "/knowledge-bases",
            {"data": {"name": "guard"}, "files": {"files": ("source.txt", b"owned content", "text/plain")}},
        )
    elif seam == "retry":
        path, kwargs = f"/knowledge-base-operations/{uuid.uuid4()}/retry", {"json": {"expected_version": 1}}
    elif seam == "update":
        method, path, kwargs = "PATCH", f"/knowledge-bases/{kb_id}", {"json": {"description": "after"}}
    elif seam == "content":
        path, kwargs = (
            f"/knowledge-bases/{kb_id}/update-files-json",
            {"json": {"action": "remove", "remove_filenames": ["source.txt"]}},
        )
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        response = await client.request(method, path, headers={"Idempotency-Key": "guard"}, **kwargs)
    assert response.status_code == (500 if seam == "file-parse-error" else 503 if unavailable else 400)
    assert response.json() == (
        {"detail": "Error creating knowledge base"}
        if seam == "file-parse-error"
        else {
            "code": "knowledge_base_scope_unavailable" if unavailable else "knowledge_base_scope_invalid",
            "message": "Knowledge-base ownership validation is temporarily unavailable."
            if unavailable
            else "Knowledge-base ownership scope is unavailable.",
            "details": None,
        }
    )
    failing_write.assert_awaited_once()
    followup.assert_not_awaited()
    assert "private-provider-token" not in caplog.text
    if seam == "file-admission":
        assert not staged.parent.exists()
    if seam in {"file-save", "file-save-cleanup-fails", "file-parse-error"}:
        cleanup.assert_awaited_once()
