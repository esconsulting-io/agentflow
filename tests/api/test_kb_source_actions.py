"""Wire validation and authorization of retries from retained source generations."""

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient
import pytest

from app.asgi import app
from app.endpoints import scope_selection
from app.endpoints.knowledge_bases import authorization, documents, refresh as refresh_endpoints, source_actions
from app.middleware.auth0_middleware import RUNTIME_SESSION_TOKEN_USE, get_current_user
from framework.batch.job_store import BatchJobAlreadyExists
from framework.budget.context import BudgetContext, BudgetSubject
from framework.knowledge.refresh import RefreshJobSubmission
from framework.knowledge.source_files import SourceGenerationConflict, SourceVersion
from framework.knowledge.source_jobs import SourceJobSubmission
from framework.plugins import ScopeOption, ScopePath, ScopeRef
from framework.plugins.contracts import PluginProviderUnavailableError
from framework.services.scoped_config_effective_service import EffectiveScopedConfig, ScopedConfigEffectiveService
from tests.api.test_kb_asgi_endpoints import (
    _set_dependency_override,
    auth_user as auth_user,
    kb_catalog as kb_catalog,
)
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.api, pytest.mark.asyncio]


@pytest.mark.parametrize("source_type", ["file", "pdf", "docx", "powerpoint", "excel"])
async def test_duplicate_upload_job_returns_conflict_and_compensates_new_objects(
    owner, monkeypatch, tmp_path, source_type
):
    from framework.knowledge import upload_staging

    kb = SimpleNamespace(
        id=str(uuid4()), source_type=source_type, vector_db_type="pgvector", created_at=datetime.now(timezone.utc)
    )
    original = tmp_path / "source.txt"
    original.write_bytes(b"New upload")
    monkeypatch.setattr(documents, "get_authorized_kb_from_database", AsyncMock(return_value=kb))
    monkeypatch.setattr(documents, "get_execution_principal", AsyncMock(return_value=owner))
    monkeypatch.setattr(upload_staging, "save_uploaded_files", AsyncMock(return_value=[str(original)]))
    monkeypatch.setattr(documents, "save_uploaded_files", AsyncMock(return_value=[str(original)]))
    storage = SimpleNamespace(upload_kb_file=AsyncMock(), delete_kb_files=AsyncMock())
    monkeypatch.setattr(documents, "get_s3_service", lambda _tenant: storage)
    message = "Source upload job identity is already in use"
    submit = AsyncMock(side_effect=BatchJobAlreadyExists(message))
    monkeypatch.setattr(documents, "submit_uploaded_source_job", submit)
    _set_dependency_override(get_current_user, owner)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/api/v1/knowledge-bases/{kb.id}/documents",
                files=[("files", ("source.txt", b"New upload", "text/plain"))],
            )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 409, response.text
    assert response.json() == {
        "request_id": response.headers["X-Request-ID"],
        "code": "source_upload_conflict",
        "message": message,
        "details": None,
        "detail": message,
    }
    source = submit.await_args.kwargs["sources"][0]
    storage.delete_kb_files.assert_awaited_once_with(kb_id=kb.id, s3_keys=[source.object_key])
    uploaded_path = storage.upload_kb_file.await_args.args[1]
    assert not Path(uploaded_path).exists()
    assert not original.exists()


@pytest.fixture
def owner(kb_catalog, auth_user):
    return authenticated_principal_fixture(
        user_id=kb_catalog["public"].created_by_user_id,
        tenant_name=auth_user.tenant_name,
        runtime_budget_context=auth_user.runtime_budget_context,
    )


async def _post_retry(kb, principal, payload, *, headers=None):
    _set_dependency_override(get_current_user, principal)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.post(f"/api/v1/knowledge-bases/{kb.id}/sources/retry", json=payload, headers=headers)
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def _target():
    return {"document_id": "supplier-file", "generation": str(uuid4())}


async def test_retry_returns_queued_job_and_new_generation_with_original_funding(kb_catalog, owner, monkeypatch):
    kb = kb_catalog["public"]
    target = _target()
    admitted = SourceVersion(document_id=target["document_id"], generation=uuid4())
    submission = SourceJobSubmission(job_id=str(uuid4()), versions=(admitted,))
    submit = AsyncMock(return_value=submission)
    monkeypatch.setattr(source_actions, "submit_failed_source_retry_job", submit)
    response = await _post_retry(kb, owner, {"sources": [target]})
    assert response.status_code == 202, response.text
    assert response.json() == {
        "kb_id": kb.id,
        "job_id": submission.job_id,
        "files_queued": 1,
        "status": "queued",
        "sources": [admitted.model_dump(mode="json")],
    }
    submit.assert_awaited_once_with(
        kb_id=UUID(kb.id),
        versions=[SourceVersion(document_id=target["document_id"], generation=UUID(target["generation"]))],
        user_id=owner.user_id,
        tenant_id=owner.tenant_name,
        budget_context=owner.runtime_budget_context,
        denied_document_ids=(),
        denied_file_names=(),
    )


@pytest.mark.parametrize("funding_available", [True, False])
async def test_retry_resolves_verified_selected_account_funding_before_queueing(
    kb_catalog, owner, monkeypatch, funding_available
):
    """An admin-selected account retry must not spend the principal's default tenant budget."""
    kb = kb_catalog["public"]
    kb.owner_scope = ScopeRef(provider="fake", scope_type="account", scope_id="athens")
    path = ScopePath(segments=(ScopeOption(ref=kb.owner_scope, display_name="Athens"),))
    admin = owner.model_copy(update={"token_scopes": ("agentflow:admin",)})
    resolve_scope = AsyncMock(return_value=("fake", path))
    monkeypatch.setattr(authorization, "resolve_admin_scope_selection", resolve_scope)
    monkeypatch.setattr(scope_selection, "resolve_admin_scope_selection", resolve_scope)
    funded = BudgetContext(
        provider="fake", funder_subject=BudgetSubject(provider="fake", subject_type="account", subject_id="athens")
    )
    resolve_funding = AsyncMock(
        return_value=funded,
        side_effect=None if funding_available else PluginProviderUnavailableError("Funding provider unavailable"),
    )
    monkeypatch.setattr(scope_selection, "resolve_budget_context", resolve_funding)
    policy = AsyncMock(
        return_value=EffectiveScopedConfig(
            provider="fake",
            path=(kb.owner_scope,),
            config={},
            sources=(),
            resource_bindings=(),
            effective_resource_bindings=(),
            resource_binding_sources=(),
        )
    )
    monkeypatch.setattr(ScopedConfigEffectiveService, "get_effective_config", policy)
    submit = AsyncMock(
        return_value=SourceJobSubmission(
            job_id=str(uuid4()), versions=(SourceVersion(document_id="supplier-file", generation=uuid4()),)
        )
    )
    monkeypatch.setattr(source_actions, "submit_failed_source_retry_job", submit)
    response = await _post_retry(
        kb,
        admin,
        {"sources": [_target()]},
        headers={
            "x-agentflow-scope-provider": "fake",
            "x-agentflow-scope-type": "account",
            "x-agentflow-scope-id": "athens",
        },
    )
    resolve_funding.assert_awaited_once()
    assert resolve_funding.await_args.kwargs["scope_path"] == path
    assert resolve_funding.await_args.kwargs["tenant_name"] == owner.tenant_name
    if funding_available:
        assert response.status_code == 202, response.text
        policy.assert_awaited_once_with(provider="fake", path=(kb.owner_scope,))
        assert submit.await_args.kwargs["budget_context"] == funded
        assert submit.await_args.kwargs["budget_context"] != owner.runtime_budget_context
    else:
        assert response.status_code == 503, response.text
        assert response.json()["detail"] == "Budget scope resolution is temporarily unavailable."
        submit.assert_not_awaited()
        policy.assert_not_awaited()


@pytest.mark.parametrize("operation", ["refresh", "reindex"])
@pytest.mark.parametrize("funding_available", [True, False])
async def test_index_jobs_resolve_selected_funding_before_queueing(
    kb_catalog, owner, monkeypatch, operation, funding_available
):
    """Rebuilding an existing KB must resolve the same funder as creating it."""
    kb = kb_catalog["public"]
    kb.owner_scope = ScopeRef(provider="fake", scope_type="account", scope_id="athens")
    path = ScopePath(segments=(ScopeOption(ref=kb.owner_scope, display_name="Athens"),))
    admin = owner.model_copy(update={"token_scopes": ("agentflow:admin",)})
    monkeypatch.setattr(authorization, "resolve_admin_scope_selection", AsyncMock(return_value=("fake", path)))
    funded = BudgetContext(
        provider="fake", funder_subject=BudgetSubject(provider="fake", subject_type="account", subject_id="athens")
    )
    resolve_funding = AsyncMock(
        return_value=funded,
        side_effect=None if funding_available else PluginProviderUnavailableError("Funding provider unavailable"),
    )
    monkeypatch.setattr(authorization, "resolve_budget_context", resolve_funding)
    job_id = str(uuid4())
    submit = AsyncMock(return_value=RefreshJobSubmission(job_id=job_id, status="queued"))
    monkeypatch.setattr(refresh_endpoints, f"submit_{operation}_job", submit)
    monkeypatch.setattr(
        refresh_endpoints,
        "get_status",
        AsyncMock(
            return_value={
                "id": job_id,
                "status": "queued",
                "processed_items": 0,
                "total_items": 1,
                "metadata": {
                    "operation": f"kb_{operation}",
                    "tenant_id": owner.tenant_name,
                    "config": {"kb_id": kb.id},
                },
            }
        ),
    )
    _set_dependency_override(get_current_user, admin)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                f"/api/v1/knowledge-bases/{kb.id}/{operation}",
                headers={
                    "x-agentflow-scope-provider": "fake",
                    "x-agentflow-scope-type": "account",
                    "x-agentflow-scope-id": "athens",
                },
            )
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    if funding_available:
        assert response.status_code == 202, response.text
        assert response.json()["job_id"] == job_id
        assert response.json()["status"] == "queued"
        assert submit.await_args.kwargs["budget_context"] == funded
        assert submit.await_args.kwargs["budget_context"] != owner.runtime_budget_context
    else:
        assert response.status_code == 503, response.text
        assert response.json() == {
            "request_id": response.headers["X-Request-ID"],
            "code": "knowledge_base_scope_unavailable",
            "message": "Knowledge-base scope resolution is temporarily unavailable.",
            "details": None,
            "detail": "Knowledge-base scope resolution is temporarily unavailable.",
        }
        submit.assert_not_awaited()
    resolve_funding.assert_awaited_once()
    assert resolve_funding.await_args.kwargs["scope_path"] == path
    assert resolve_funding.await_args.kwargs["tenant_name"] == owner.tenant_name


@pytest.mark.parametrize("rejection", ["public_non_owner", "budget_unavailable"])
async def test_retry_rejects_before_queue_admission(kb_catalog, auth_user, owner, monkeypatch, rejection):
    kb = kb_catalog["public"]
    principal = auth_user
    if rejection == "budget_unavailable":
        principal = owner.model_copy(update={"runtime_budget_context": None})
    submit = AsyncMock(
        return_value=SourceJobSubmission(
            job_id=str(uuid4()), versions=(SourceVersion(document_id="unused", generation=uuid4()),)
        )
    )
    monkeypatch.setattr(source_actions, "submit_failed_source_retry_job", submit)
    response = await _post_retry(kb, principal, {"sources": [_target()]})
    if rejection == "public_non_owner":
        assert response.status_code == 404
        assert response.json() == {
            "request_id": response.headers["X-Request-ID"],
            "code": "knowledge_base_not_found",
            "message": f"Knowledge base '{kb.id}' not found.",
            "details": {"knowledge_base_id": kb.id},
            "detail": {
                "code": "knowledge_base_not_found",
                "error_code": "knowledge_base_not_found",
                "message": f"Knowledge base '{kb.id}' not found.",
                "knowledge_base_id": kb.id,
            },
        }
    else:
        assert response.status_code == 503
        assert response.json() == {
            "request_id": response.headers["X-Request-ID"],
            "code": "source_retry_budget_unavailable",
            "message": "Budget context is unavailable for retry.",
            "details": None,
            "detail": "Budget context is unavailable for retry.",
        }
    submit.assert_not_awaited()


@pytest.mark.parametrize("invalid", ["empty", "duplicate", "id_number", "id_whitespace", "generation_text", "extra"])
async def test_retry_rejects_malformed_selection_at_the_http_boundary(kb_catalog, owner, monkeypatch, invalid):
    kb = kb_catalog["public"]
    target = _target()
    payload = {"sources": [target]}
    if invalid == "empty":
        payload["sources"] = []
    elif invalid == "duplicate":
        payload["sources"] = [target, target]
    elif invalid == "id_number":
        target["document_id"] = 42
    elif invalid == "id_whitespace":
        target["document_id"] = " supplier-file"
    elif invalid == "generation_text":
        target["generation"] = "latest"
    else:
        target["object_key"] = "knowledge_bases/other/private.txt"
    submit = AsyncMock(
        return_value=SourceJobSubmission(
            job_id=str(uuid4()), versions=(SourceVersion(document_id="unused", generation=uuid4()),)
        )
    )
    monkeypatch.setattr(source_actions, "submit_failed_source_retry_job", submit)
    response = await _post_retry(kb, owner, payload)
    assert response.status_code == 422, response.text
    submit.assert_not_awaited()


async def test_retry_carries_signed_file_denials_to_atomic_admission(kb_catalog, owner, monkeypatch):
    kb = kb_catalog["public"]
    kb.owner_scope = ScopeRef(provider="fake", scope_type="account", scope_id="athens")
    principal = owner.model_copy(
        update={
            "token_use": RUNTIME_SESSION_TOKEN_USE,
            "runtime_provider": "fake",
            "runtime_scope_path": ({"provider": "fake", "scopeType": "account", "scopeId": "athens"},),
            "runtime_context": {
                "effectiveConfigDetail": {
                    "resourceDecisions": [
                        {
                            "version": "v1",
                            "registered": True,
                            "strategy": "partitioned",
                            "resource_type": "managed_file",
                            "resource_id": resource_id,
                            "binding_action": "remove",
                            "enabled": False,
                            "binding_document": {},
                            "scope_type": "account",
                            "scope_id": "athens",
                        }
                        for resource_id in (f"{kb.id}/denied-doc", "denied.md", f"{uuid4()}/foreign-doc")
                    ]
                }
            },
        }
    )
    message = "Sources changed, are unavailable, or cannot be retried. Reload the file list."
    submit = AsyncMock(side_effect=SourceGenerationConflict(message))
    monkeypatch.setattr(source_actions, "submit_failed_source_retry_job", submit)
    response = await _post_retry(kb, principal, {"sources": [_target()]})
    assert response.status_code == 409, response.text
    assert response.json() == {
        "request_id": response.headers["X-Request-ID"],
        "code": "source_retry_conflict",
        "message": message,
        "details": None,
        "detail": message,
    }
    assert submit.await_args.kwargs["denied_document_ids"] == ("denied-doc", "denied.md")
    assert submit.await_args.kwargs["denied_file_names"] == ("denied.md",)
