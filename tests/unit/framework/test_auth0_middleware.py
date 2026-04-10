import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from starlette.requests import Request

from framework.middleware import auth0_middleware


def _credentials() -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials="test-token")


def _request(headers: dict[str, str] | None = None) -> Request:
    encoded_headers = [
        (key.lower().encode("latin-1"), value.encode("latin-1")) for key, value in (headers or {}).items()
    ]
    return Request({"type": "http", "headers": encoded_headers})


def test_get_jwks_client_reuses_cached_client_for_same_issuer(monkeypatch):
    class DummyClient:
        def __init__(self, url: str) -> None:
            self.url = url

    monkeypatch.setattr(auth0_middleware.settings, "AUTH0_M2M_ISSUER", "https://issuer-a.example.com/")
    monkeypatch.setattr(auth0_middleware.settings, "AUTH0_ISSUER", None)
    monkeypatch.setattr(auth0_middleware.settings, "AUTH0_DOMAIN", None)
    monkeypatch.setattr(auth0_middleware.jwt, "PyJWKClient", DummyClient)
    monkeypatch.setattr(auth0_middleware, "_jwks_clients", {})

    first = auth0_middleware._get_jwks_client()
    second = auth0_middleware._get_jwks_client()

    assert first is second
    assert first.url == "https://issuer-a.example.com/.well-known/jwks.json"


def test_get_jwks_client_caches_by_issuer(monkeypatch):
    class DummyClient:
        def __init__(self, url: str) -> None:
            self.url = url

    monkeypatch.setattr(auth0_middleware.settings, "AUTH0_M2M_ISSUER", "https://issuer-a.example.com/")
    monkeypatch.setattr(auth0_middleware.settings, "AUTH0_ISSUER", None)
    monkeypatch.setattr(auth0_middleware.settings, "AUTH0_DOMAIN", None)
    monkeypatch.setattr(auth0_middleware.jwt, "PyJWKClient", DummyClient)
    monkeypatch.setattr(auth0_middleware, "_jwks_clients", {})

    first = auth0_middleware._get_jwks_client()
    monkeypatch.setattr(auth0_middleware.settings, "AUTH0_M2M_ISSUER", "https://issuer-b.example.com/")
    second = auth0_middleware._get_jwks_client()

    assert first is not second
    assert first.url == "https://issuer-a.example.com/.well-known/jwks.json"
    assert second.url == "https://issuer-b.example.com/.well-known/jwks.json"


@pytest.mark.asyncio
async def test_get_current_user_rejects_invalid_tenant_claim(monkeypatch):
    async def fake_read_user_cache(_auth0_user_id: str) -> dict:
        return {
            "email": "user@example.com",
            "name": "User Name",
            "syncly": {"tenant": "tenant.with.dot"},
        }

    def fake_decode(_token: str, *, options: dict) -> dict:
        assert options == {"verify_signature": False}
        return {"sub": "auth0|user-1"}

    def fail_if_set_tenant_called(_tenant_name: str | None) -> None:
        raise AssertionError("set_current_tenant should not be called for invalid tenant claims")

    monkeypatch.setattr(auth0_middleware, "read_user_cache", fake_read_user_cache)
    monkeypatch.setattr(auth0_middleware.jwt, "decode", fake_decode)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", fail_if_set_tenant_called)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_user(_credentials())

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "User account has an invalid tenant mapping. Contact your administrator."


@pytest.mark.asyncio
async def test_get_current_user_fails_closed_when_tenant_context_set_fails(monkeypatch):
    async def fake_read_user_cache(_auth0_user_id: str) -> dict:
        return {
            "email": "user@example.com",
            "name": "User Name",
            "syncly": {"tenant": "tenant-good"},
        }

    def fake_decode(_token: str, *, options: dict) -> dict:
        assert options == {"verify_signature": False}
        return {"sub": "auth0|user-1"}

    def failing_set_current_tenant(_tenant_name: str | None) -> None:
        raise ValueError("contextvar failure")

    monkeypatch.setattr(auth0_middleware, "read_user_cache", fake_read_user_cache)
    monkeypatch.setattr(auth0_middleware.jwt, "decode", fake_decode)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", failing_set_current_tenant)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_user(_credentials())

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Unable to initialize tenant context for this request."


@pytest.mark.asyncio
async def test_get_current_user_sets_tenant_context_on_valid_cached_user(monkeypatch):
    async def fake_read_user_cache(_auth0_user_id: str) -> dict:
        return {
            "email": "user@example.com",
            "name": "User Name",
            "syncly": {"tenant": "tenant-good"},
        }

    def fake_decode(_token: str, *, options: dict) -> dict:
        assert options == {"verify_signature": False}
        return {"sub": "auth0|user-1"}

    seen: list[str | None] = []

    def capture_set_current_tenant(tenant_name: str | None) -> None:
        seen.append(tenant_name)

    monkeypatch.setattr(auth0_middleware, "read_user_cache", fake_read_user_cache)
    monkeypatch.setattr(auth0_middleware.jwt, "decode", fake_decode)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", capture_set_current_tenant)

    user = await auth0_middleware.get_current_user(_credentials())

    assert user.auth0_user_id == "auth0|user-1"
    assert user.email == "user@example.com"
    assert user.tenant_name == "tenant-good"
    assert seen == ["tenant-good"]


@pytest.mark.asyncio
async def test_get_current_principal_rejects_machine_token_without_required_headers(monkeypatch):
    def fake_decode(_token: str, *, options: dict) -> dict:
        assert options == {"verify_signature": False}
        return {"sub": "svc-client@clients", "gty": "client-credentials"}

    async def fake_verify_machine_token(_token: str) -> dict:
        return {"sub": "svc-client@clients", "gty": "client-credentials"}

    monkeypatch.setattr(auth0_middleware.jwt, "decode", fake_decode)
    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_principal(_request(), _credentials())

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Missing required header: snc-tenant"


@pytest.mark.asyncio
async def test_get_current_principal_rejects_invalid_machine_tenant_header(monkeypatch):
    def fake_decode(_token: str, *, options: dict) -> dict:
        assert options == {"verify_signature": False}
        return {"sub": "svc-client@clients", "gty": "client-credentials"}

    async def fake_verify_machine_token(_token: str) -> dict:
        return {"sub": "svc-client@clients", "gty": "client-credentials"}

    monkeypatch.setattr(auth0_middleware.jwt, "decode", fake_decode)
    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_principal(
            _request({"snc-tenant": "bad.tenant", "snc-userid": "service-user"}),
            _credentials(),
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Machine token request provided an invalid tenant header."


@pytest.mark.asyncio
async def test_get_current_principal_sets_tenant_context_for_valid_machine_token(monkeypatch):
    def fake_decode(_token: str, *, options: dict) -> dict:
        assert options == {"verify_signature": False}
        return {"sub": "svc-client@clients", "gty": "client-credentials"}

    async def fake_verify_machine_token(_token: str) -> dict:
        return {
            "sub": "svc-client@clients",
            "gty": "client-credentials",
            "azp": "svc-client-id",
            "scope": "agentflow:m2m",
        }

    seen: list[str | None] = []

    def capture_set_current_tenant(tenant_name: str | None) -> None:
        seen.append(tenant_name)

    monkeypatch.setattr(auth0_middleware.jwt, "decode", fake_decode)
    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", capture_set_current_tenant)

    principal = await auth0_middleware.get_current_principal(
        _request({"snc-tenant": "tenant-good", "snc-userid": "service-user"}),
        _credentials(),
    )

    assert principal.principal_type == "machine"
    assert principal.auth0_user_id == "service-user"
    assert principal.email == "service-user"
    assert principal.name == "svc-client-id"
    assert principal.tenant_name == "tenant-good"
    assert principal.token_subject == "svc-client@clients"
    assert seen == ["tenant-good"]
