"""Workflow file reads retain the delegated user's attachment ACL over HTTP."""

from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.security import SecurityScopes
from httpx import ASGITransport, AsyncClient
import pytest

from agentflow_core.app.endpoints import attachment_access, attachments
from agentflow_core.app.middleware.auth import dependencies as auth_dependencies
from agentflow_core.identity.principal import AuthenticatedPrincipal, DelegatedActor
from agentflow_core.utils.principal_ref import parse_canonical_principal_id
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["metadata", "download"])
@pytest.mark.parametrize(
    "kind,expected",
    [
        ("user", 200),
        ("delegated", 200),
        ("unscoped", 403),
        ("service", 403),
        ("other-user", 404),
        ("other-tenant", 404),
    ],
)
async def test_attachment_read_uses_verified_user_scope_and_ownership(monkeypatch, route, kind, expected):
    file_id = RealTestDataFactory.create_uuid()
    owner = canonical_test_user_id("auth0|file-owner")
    identity = parse_canonical_principal_id(canonical_test_user_id("auth0|other") if kind == "other-user" else owner)
    service = parse_canonical_principal_id(canonical_test_user_id("svc|workflow", kind="service"))
    principal = authenticated_principal_fixture(
        identity=service if kind == "service" else identity,
        credential_identity=identity if kind == "user" else service,
        delegated_actor=None if kind in {"user", "service"} else DelegatedActor(identity=identity),
        tenant_name="elsewhere" if kind == "other-tenant" else "tenant-a",
        token_scopes=[] if kind in {"unscoped", "user"} else ["agentflow:conversations"],
    )

    # Stub token verification only: FastAPI still resolves the route's declared
    # ``Security(get_current_principal, scopes=...)`` scopes, and the real
    # delegated-scope check and attachment ACL run on the verified principal.
    async def verified_principal(security_scopes: SecurityScopes) -> AuthenticatedPrincipal:
        auth_dependencies._require_delegated_principal_scopes(principal, tuple(security_scopes.scopes))
        return principal

    payload = b"%PDF-1.7\nfixture"
    metadata = {
        "file_id": file_id,
        "original_name": "Review.pdf",
        "file_type": ".pdf",
        "file_size": len(payload),
        "content_type": "application/pdf",
        "uploaded_by_user_id": owner,
        "s3_key": f"attachments/{file_id}",
    }

    async def read_metadata(_file_id, tenant):
        assert _file_id == file_id
        return metadata if tenant == "tenant-a" else None

    monkeypatch.setattr(attachment_access, "get_attachment_metadata", read_metadata)
    storage = AsyncMock()
    storage.download_file.return_value = payload
    monkeypatch.setattr(attachments, "get_s3_service", lambda _tenant: storage)
    app = FastAPI()
    app.include_router(attachments.universal_router, prefix="/api/v1")
    app.dependency_overrides[auth_dependencies.get_current_principal] = verified_principal
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/api/v1/attachments/{file_id}/{route}")
    assert response.status_code == expected, response.text
    if expected != 200:
        storage.download_file.assert_not_awaited()
    elif route == "download":
        assert response.content == payload
        assert response.headers["content-type"] == "application/pdf"
    else:
        assert response.json()["original_name"] == "Review.pdf"
