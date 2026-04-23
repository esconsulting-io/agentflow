from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
import pytest
from starlette.requests import Request

from framework.middleware import auth0_middleware


def _credentials() -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials="test-token")


def _request(headers: dict[str, str] | None = None) -> Request:
    encoded_headers = [
        (key.lower().encode("latin-1"), value.encode("latin-1")) for key, value in (headers or {}).items()
    ]
    return Request({"type": "http", "headers": encoded_headers})


def _auth0_user(*, user_id: str = "auth0|user-1", tenant: str = "tenant-good") -> auth0_middleware.Auth0User:
    return auth0_middleware.Auth0User(
        auth0_user_id=user_id,
        email="user@example.com",
        tenant_name=tenant,
        name="User Name",
        auth0_tenant_id=None,
    )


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
    async def fake_verify_user_token(_token: str) -> dict:
        return {"sub": "auth0|user-1"}

    async def fake_read_user_cache(_auth0_user_id: str) -> dict:
        return {
            "email": "user@example.com",
            "name": "User Name",
            "syncly": {"tenant": "tenant.with.dot"},
        }

    def fail_if_set_tenant_called(_tenant_name: str | None) -> None:
        raise AssertionError("set_current_tenant should not be called for invalid tenant claims")

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "read_user_cache", fake_read_user_cache)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", fail_if_set_tenant_called)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_user(_credentials())

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "User account has an invalid tenant mapping. Contact your administrator."


@pytest.mark.asyncio
async def test_get_current_user_fails_closed_when_tenant_context_set_fails(monkeypatch):
    async def fake_verify_user_token(_token: str) -> dict:
        return {"sub": "auth0|user-1"}

    async def fake_read_user_cache(_auth0_user_id: str) -> dict:
        return {
            "email": "user@example.com",
            "name": "User Name",
            "syncly": {"tenant": "tenant-good"},
        }

    def failing_set_current_tenant(_tenant_name: str | None) -> None:
        raise ValueError("contextvar failure")

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "read_user_cache", fake_read_user_cache)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", failing_set_current_tenant)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_user(_credentials())

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Unable to initialize tenant context for this request."


@pytest.mark.asyncio
async def test_get_current_user_sets_tenant_context_on_valid_cached_user(monkeypatch):
    async def fake_verify_user_token(_token: str) -> dict:
        return {"sub": "auth0|user-1"}

    async def fake_read_user_cache(_auth0_user_id: str) -> dict:
        return {
            "email": "user@example.com",
            "name": "User Name",
            "syncly": {"tenant": "tenant-good"},
        }

    seen: list[str | None] = []

    def capture_set_current_tenant(tenant_name: str | None) -> None:
        seen.append(tenant_name)

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "read_user_cache", fake_read_user_cache)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", capture_set_current_tenant)

    user = await auth0_middleware.get_current_user(_credentials())

    assert user.auth0_user_id == "auth0|user-1"
    assert user.email == "user@example.com"
    assert user.tenant_name == "tenant-good"
    assert seen == ["tenant-good"]


@pytest.mark.asyncio
async def test_get_current_user_cache_miss_fetches_auth0_and_writes_cache(monkeypatch):
    async def fake_verify_user_token(_token: str) -> dict:
        return {"sub": "auth0|user-1"}

    async def fake_read_user_cache(_auth0_user_id: str) -> dict | None:
        return None

    async def fake_get_user_info_from_auth0(_access_token: str) -> dict:
        return {
            "email": "user@example.com",
            "name": "User Name",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant_id": "tenant-id-1",
        }

    seen: dict[str, object] = {}

    async def fake_write_user_cache(auth0_user_id: str, user_info: dict) -> None:
        seen["cache_user_id"] = auth0_user_id
        seen["cache_user_info"] = user_info

    def capture_set_current_tenant(tenant_name: str | None) -> None:
        seen["tenant"] = tenant_name

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "read_user_cache", fake_read_user_cache)
    monkeypatch.setattr(auth0_middleware, "get_user_info_from_auth0", fake_get_user_info_from_auth0)
    monkeypatch.setattr(auth0_middleware, "write_user_cache", fake_write_user_cache)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", capture_set_current_tenant)

    user = await auth0_middleware.get_current_user(_credentials())

    assert user.auth0_user_id == "auth0|user-1"
    assert user.tenant_name == "tenant-good"
    assert seen["cache_user_id"] == "auth0|user-1"
    assert seen["tenant"] == "tenant-good"
    cached_user_info = seen["cache_user_info"]
    assert isinstance(cached_user_info, dict)
    assert cached_user_info["syncly"]["tenant"] == "tenant-good"
    assert cached_user_info["syncly"]["tenant_id"] == "tenant-id-1"


@pytest.mark.asyncio
async def test_get_current_user_rejects_when_user_verification_fails(monkeypatch):
    async def fake_verify_user_token(_token: str) -> dict:
        raise HTTPException(status_code=401, detail="Invalid user token")

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_user(_credentials())

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "Invalid user token"


@pytest.mark.asyncio
async def test_get_current_principal_rejects_machine_token_without_required_headers(monkeypatch):
    async def fake_verify_user_token(_token: str) -> dict:
        raise HTTPException(status_code=401, detail="Invalid user token")

    async def fake_verify_machine_token(_token: str) -> dict:
        return {"sub": "svc-client@clients", "gty": "client-credentials"}

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_principal(_request(), _credentials())

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Missing required header: snc-tenant"


@pytest.mark.asyncio
async def test_get_current_principal_rejects_invalid_machine_tenant_header(monkeypatch):
    async def fake_verify_user_token(_token: str) -> dict:
        raise HTTPException(status_code=401, detail="Invalid user token")

    async def fake_verify_machine_token(_token: str) -> dict:
        return {
            "sub": "svc-client@clients",
            "gty": "client-credentials",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "bad.tenant",
        }

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_principal(
            _request({"snc-tenant": "bad.tenant", "snc-userid": "service-user"}),
            _credentials(),
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Machine token includes an invalid tenant claim."


@pytest.mark.asyncio
async def test_get_current_principal_requires_machine_token_tenant_claim(monkeypatch):
    async def fake_verify_user_token(_token: str) -> dict:
        raise HTTPException(status_code=401, detail="Invalid user token")

    async def fake_verify_machine_token(_token: str) -> dict:
        return {"sub": "svc-client@clients", "gty": "client-credentials"}

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_principal(
            _request({"snc-tenant": "tenant-good", "snc-userid": "service-user"}),
            _credentials(),
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Machine token is missing required tenant claim."


@pytest.mark.asyncio
async def test_get_current_principal_rejects_mismatched_machine_tenant_claim(monkeypatch):
    async def fake_verify_user_token(_token: str) -> dict:
        raise HTTPException(status_code=401, detail="Invalid user token")

    async def fake_verify_machine_token(_token: str) -> dict:
        return {
            "sub": "svc-client@clients",
            "gty": "client-credentials",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-from-token",
        }

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_principal(
            _request({"snc-tenant": "tenant-from-header", "snc-userid": "service-user"}),
            _credentials(),
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Machine token tenant claim does not match snc-tenant header."


@pytest.mark.asyncio
async def test_get_current_principal_sets_tenant_context_for_valid_machine_token(monkeypatch):
    async def fake_verify_user_token(_token: str) -> dict:
        raise HTTPException(status_code=401, detail="Invalid user token")

    async def fake_verify_machine_token(_token: str) -> dict:
        return {
            "sub": "svc-client@clients",
            "gty": "client-credentials",
            "azp": "svc-client-id",
            "scope": "agentflow:m2m",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        }

    seen: list[str | None] = []

    def capture_set_current_tenant(tenant_name: str | None) -> None:
        seen.append(tenant_name)

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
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


@pytest.mark.asyncio
async def test_get_current_principal_uses_user_path_when_user_token_is_valid(monkeypatch):
    async def fake_verify_user_token(_token: str) -> dict:
        return {"sub": "auth0|user-1"}

    async def fail_machine_verification(_token: str) -> dict:
        raise AssertionError("_verify_machine_token should not be called for valid user tokens")

    async def fake_read_user_cache(_auth0_user_id: str) -> dict:
        return {"email": "user@example.com", "name": "User Name", "syncly": {"tenant": "tenant-good"}}

    seen: list[str | None] = []

    def capture_set_current_tenant(tenant_name: str | None) -> None:
        seen.append(tenant_name)

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fail_machine_verification)
    monkeypatch.setattr(auth0_middleware, "read_user_cache", fake_read_user_cache)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", capture_set_current_tenant)

    principal = await auth0_middleware.get_current_principal(_request(), _credentials())

    assert principal.principal_type == "user"
    assert principal.auth0_user_id == "auth0|user-1"
    assert principal.tenant_name == "tenant-good"
    assert seen == ["tenant-good"]


@pytest.mark.asyncio
async def test_get_optional_user_returns_none_without_credentials(monkeypatch):
    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", False)
    assert await auth0_middleware.get_optional_user(None) is None


@pytest.mark.asyncio
async def test_get_optional_user_returns_dev_user_when_bypass_enabled_without_credentials(monkeypatch):
    expected_dev_user = _auth0_user(user_id="dev|local-user", tenant="dev-tenant")
    seen: list[str | None] = []

    def capture_set_current_tenant(tenant_name: str | None) -> None:
        seen.append(tenant_name)

    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", True)
    monkeypatch.setattr(auth0_middleware, "_get_dev_user", lambda: expected_dev_user)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", capture_set_current_tenant)

    user = await auth0_middleware.get_optional_user(None)

    assert user == expected_dev_user
    assert seen == ["dev-tenant"]


@pytest.mark.asyncio
async def test_get_optional_user_uses_get_current_user_when_credentials_present(monkeypatch):
    expected_user = _auth0_user()

    async def fake_get_current_user(_credentials: HTTPAuthorizationCredentials | None) -> auth0_middleware.Auth0User:
        return expected_user

    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", True)
    monkeypatch.setattr(auth0_middleware, "get_current_user", fake_get_current_user)

    user = await auth0_middleware.get_optional_user(_credentials())
    assert user == expected_user


@pytest.mark.asyncio
async def test_get_current_user_returns_dev_user_when_bypass_enabled_and_no_credentials(monkeypatch):
    expected_dev_user = _auth0_user(user_id="dev|local-user", tenant="dev-tenant")
    seen: list[str | None] = []

    def capture_set_current_tenant(tenant_name: str | None) -> None:
        seen.append(tenant_name)

    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", True)
    monkeypatch.setattr(auth0_middleware, "_get_dev_user", lambda: expected_dev_user)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", capture_set_current_tenant)

    user = await auth0_middleware.get_current_user(None)

    assert user == expected_dev_user
    assert seen == ["dev-tenant"]


def test_parse_special_keys_extracts_syncly_claims():
    payload = {
        "sub": "auth0|user-1",
        f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant_id": "tenant-id-1",
    }

    parsed = auth0_middleware.parse_special_keys(payload)

    assert parsed["sub"] == "auth0|user-1"
    assert parsed["syncly"] == {"tenant": "tenant-good", "tenant_id": "tenant-id-1"}
    assert f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant" not in parsed
    assert f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant_id" not in parsed


def test_parse_special_keys_accepts_namespace_without_trailing_slash(monkeypatch):
    monkeypatch.setattr(auth0_middleware, "AUTH0_CLAIM_NAMESPACE", "https://tenant.example.com")
    monkeypatch.setattr(auth0_middleware, "AUTH0_KEY_PREFIX", "https://tenant.example.com/")

    payload = {
        "sub": "auth0|user-1",
        "https://tenant.example.com/tenant": "tenant-good",
        "https://tenant.example.com/tenant_id": "tenant-id-1",
    }

    parsed = auth0_middleware.parse_special_keys(payload)

    assert parsed["syncly"] == {"tenant": "tenant-good", "tenant_id": "tenant-id-1"}
    assert "https://tenant.example.com/tenant" not in parsed
    assert "https://tenant.example.com/tenant_id" not in parsed


def test_extract_machine_token_tenant_accepts_namespace_without_trailing_slash(monkeypatch):
    monkeypatch.setattr(auth0_middleware, "AUTH0_CLAIM_NAMESPACE", "https://tenant.example.com")
    monkeypatch.setattr(auth0_middleware, "AUTH0_KEY_PREFIX", "https://tenant.example.com/")

    claims = {
        "sub": "svc-client@clients",
        "gty": "client-credentials",
        "https://tenant.example.com/tenant": "tenant-good",
    }

    assert auth0_middleware._extract_machine_token_tenant(claims) == "tenant-good"


# ---------------------------------------------------------------------------
# Usage-context ContextVar population (billing PR 2).
#
# The auth dependency must populate the ``request_user_id`` /
# ``request_principal_type`` ContextVars in every branch that resolves a
# principal — user token, machine token, and dev-user bypass — so the
# LLM usage writer (PR 3) has attribution for the row it inserts.
# ---------------------------------------------------------------------------


@pytest.fixture
def _reset_usage_context():
    """Snapshot + restore usage-context vars so tests don't leak into siblings."""
    from framework.observability.usage_context import (
        request_principal_type,
        request_user_id,
    )

    user_token = request_user_id.set(None)
    principal_token = request_principal_type.set("system")
    try:
        yield
    finally:
        request_principal_type.reset(principal_token)
        request_user_id.reset(user_token)


@pytest.mark.asyncio
async def test_user_token_sets_usage_context_to_human(monkeypatch, _reset_usage_context):
    """A real user Auth0 token populates ContextVars as ``(user_id, "human")``."""
    from framework.observability.usage_context import (
        request_principal_type,
        request_user_id,
    )

    async def fake_verify_user_token(_token: str) -> dict:
        return {"sub": "auth0|user-1"}

    async def fake_read_user_cache(_auth0_user_id: str) -> dict:
        return {
            "email": "user@example.com",
            "name": "User Name",
            "syncly": {"tenant": "tenant-good"},
        }

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "read_user_cache", fake_read_user_cache)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    await auth0_middleware.get_current_user(_credentials())

    assert request_user_id.get() == "auth0|user-1"
    assert request_principal_type.get() == "human"


@pytest.mark.asyncio
async def test_machine_token_sets_usage_context_to_service(monkeypatch, _reset_usage_context):
    """A verified M2M token populates ContextVars as ``(snc-userid, "service")``.

    ``auth0_user_id`` for machine principals is the ``snc-userid`` header
    (the on-behalf-of identity the caller declared), matching what
    ``_get_machine_principal`` assigns.
    """
    from framework.observability.usage_context import (
        request_principal_type,
        request_user_id,
    )

    async def fake_verify_user_token(_token: str) -> dict:
        raise HTTPException(status_code=401, detail="Invalid user token")

    async def fake_verify_machine_token(_token: str) -> dict:
        return {
            "sub": "svc-client@clients",
            "gty": "client-credentials",
            "azp": "svc-client-id",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        }

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    await auth0_middleware.get_current_principal(
        _request({"snc-tenant": "tenant-good", "snc-userid": "on-behalf-of-user"}),
        _credentials(),
    )

    assert request_user_id.get() == "on-behalf-of-user"
    assert request_principal_type.get() == "service"


@pytest.mark.asyncio
async def test_dev_auth_bypass_sets_usage_context_to_human(monkeypatch, _reset_usage_context):
    """Dev-mode bypass is still a human user — not a background "system" task."""
    from framework.observability.usage_context import (
        request_principal_type,
        request_user_id,
    )

    expected_dev_user = _auth0_user(user_id="dev|local-user", tenant="dev-tenant")

    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", True)
    monkeypatch.setattr(auth0_middleware, "_get_dev_user", lambda: expected_dev_user)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    await auth0_middleware.get_current_user(None)

    assert request_user_id.get() == "dev|local-user"
    assert request_principal_type.get() == "human"


def test_apply_usage_context_rejects_unknown_auth0_principal_type(_reset_usage_context):
    """Unknown auth0 principal types fail loud — no silent fallback to "system"."""
    with pytest.raises(ValueError, match="Unknown Auth0 principal_type"):
        auth0_middleware._apply_usage_context(user_id="irrelevant", auth0_principal_type="alien")


def test_apply_usage_context_maps_user_to_human(_reset_usage_context):
    from framework.observability.usage_context import (
        request_principal_type,
        request_user_id,
    )

    auth0_middleware._apply_usage_context(user_id="auth0|u", auth0_principal_type="user")

    assert request_user_id.get() == "auth0|u"
    assert request_principal_type.get() == "human"


def test_apply_usage_context_maps_machine_to_service(_reset_usage_context):
    from framework.observability.usage_context import (
        request_principal_type,
        request_user_id,
    )

    auth0_middleware._apply_usage_context(user_id="svc-user", auth0_principal_type="machine")

    assert request_user_id.get() == "svc-user"
    assert request_principal_type.get() == "service"
