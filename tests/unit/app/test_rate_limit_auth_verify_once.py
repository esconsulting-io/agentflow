"""Verify-once contract across the heavy-route rate limiter and auth dependency.

The heavy-route rate limiter (``HeavyRouteRateLimitMiddleware``) and the FastAPI
auth dependency both need the verified identity of the same bearer token. These
tests pin the optimization that the JWKS signature verification runs EXACTLY
ONCE per request: the limiter records the verified ``(kind, claims)`` on the
shared ``scope["state"]`` and the dependency reuses it instead of re-verifying
the identical token. Security invariants (request-scoped, exact-token,
success-only, forged-claim rejection, bucket identity) are pinned alongside.
"""

from __future__ import annotations

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
import pytest
from starlette.requests import Request

from app.middleware import auth0_middleware, rate_limit
from framework.identity.principal import PrincipalRef

_HEAVY_SCOPE_PATH = "/api/v1/batches"


def _heavy_scope(token: str, *, client_ip: str = "203.0.113.7") -> dict[str, object]:
    """An ASGI scope for a heavy POST route carrying a bearer token."""
    return {
        "type": "http",
        "method": "POST",
        "path": _HEAVY_SCOPE_PATH,
        "client": (client_ip, 12345),
        "headers": [
            (b"authorization", f"Bearer {token}".encode("ascii")),
            (b"snc-tenant", b"tenant-good"),
            (b"snc-userid", b"svc-client@clients"),
        ],
    }


async def _receive() -> dict[str, object]:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _drive_middleware(scope: dict[str, object]) -> int:
    """Run the rate limiter over ``scope`` (Redis disabled → fail-open) and
    return the downstream HTTP status. The bucket identity (and therefore the
    request-scoped verified-token cache) is resolved before the Redis call, so
    fail-open still populates ``scope['state']``."""
    statuses: list[int] = []

    async def _app(_scope, _receive_fn, send):
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def _send(message):
        if message["type"] == "http.response.start":
            statuses.append(int(message["status"]))

    from app.asgi import app

    middleware = rate_limit.HeavyRouteRateLimitMiddleware(_app, routes=app.routes, limit_per_minute=10)
    await middleware(scope, _receive, _send)
    return statuses[0]


async def _no_redis() -> None:
    return None


def _patch_tenant_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _name: None)
    monkeypatch.setattr(auth0_middleware, "set_tenant_context", lambda _name: None)


class _VerifierSpies:
    """Counting stubs for the three signed verifiers, returning canned claims."""

    def __init__(self) -> None:
        self.calls: dict[str, int] = {"user": 0, "machine": 0, "auth_service": 0}

    def install(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        user_claims: dict | None = None,
        machine_claims: dict | None = None,
        auth_service_claims: dict | None = None,
        unverified_claims: dict | None = None,
    ) -> None:
        # The signature-independent classification peek routes to the right
        # verifier. Default to a plain user payload (no gty/sub-@clients, no
        # auth-service issuer) so an opaque test token routes to ``_verify_user``.
        peek = unverified_claims if unverified_claims is not None else {"sub": "auth0|user-1"}

        def _unverified(_token: str) -> dict:
            return dict(peek)

        monkeypatch.setattr(auth0_middleware, "_unverified_token_claims", _unverified)

        async def _user(_token: str) -> dict:
            self.calls["user"] += 1
            if user_claims is None:
                raise HTTPException(status_code=401, detail="Invalid user token")
            return dict(user_claims)

        async def _machine(_token: str) -> dict:
            self.calls["machine"] += 1
            if machine_claims is None:
                raise HTTPException(status_code=401, detail="Invalid machine token")
            return dict(machine_claims)

        async def _auth_service(_token: str, *, unverified_claims: dict | None = None) -> dict:
            self.calls["auth_service"] += 1
            if auth_service_claims is None:
                raise HTTPException(status_code=401, detail="Invalid auth-service token")
            return dict(auth_service_claims)

        monkeypatch.setattr(auth0_middleware, "_verify_user_token", _user)
        monkeypatch.setattr(auth0_middleware, "_verify_machine_token", _machine)
        monkeypatch.setattr(auth0_middleware, "_verify_auth_service_token", _auth_service)


def _credentials(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


@pytest.mark.protected_behavior("security-0232")
async def test_user_token_verified_exactly_once_across_middleware_and_principal(monkeypatch):
    from framework.context.tool_context import clear_context

    _patch_tenant_binding(monkeypatch)
    monkeypatch.setattr(rate_limit, "get_shared_redis", _no_redis)
    monkeypatch.setattr(
        auth0_middleware.settings,
        "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES",
        "https://agentflow.example.com/|https://api.useagentflow.co",
    )

    spies = _VerifierSpies()
    user_claims = {
        "iss": "https://agentflow.example.com/",
        "sub": "auth0|user-1",
        "email": "user@example.com",
        "name": "User Name",
        f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
    }
    spies.install(monkeypatch, user_claims=user_claims)

    token = "user.heavy.token"
    scope = _heavy_scope(token)

    status = await _drive_middleware(scope)
    assert status == 204
    # The limiter resolved (and cached) the verified tenant.
    assert scope["state"][auth0_middleware._VERIFIED_TOKEN_STATE] == token
    assert scope["state"][auth0_middleware._VERIFIED_TOKEN_KIND_STATE] == "user"

    request = Request(scope, _receive)
    try:
        principal = await auth0_middleware.get_current_principal(request, _credentials(token))
    finally:
        clear_context()

    assert principal.principal_kind == "human"
    assert (
        principal.user_id
        == PrincipalRef(
            provider="auth0",
            issuer="https://agentflow.example.com",
            subject="auth0|user-1",
            kind="human",
        ).user_id
    )
    assert principal.tenant_name == "tenant-good"
    # Exactly one signature verification total across the whole request.
    assert spies.calls == {"user": 1, "machine": 0, "auth_service": 0}


@pytest.mark.protected_behavior("security-0230")
async def test_machine_token_verified_exactly_once_across_middleware_and_principal(monkeypatch):
    from framework.context.tool_context import clear_context

    _patch_tenant_binding(monkeypatch)
    monkeypatch.setattr(rate_limit, "get_shared_redis", _no_redis)

    spies = _VerifierSpies()
    machine_claims = {
        "iss": "https://agentflow.example.com/",
        "sub": "svc-client@clients",
        "gty": "client-credentials",
        "azp": "svc-client-id",
        f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
    }
    spies.install(
        monkeypatch,
        machine_claims=machine_claims,
        unverified_claims={"sub": "svc-client@clients", "gty": "client-credentials"},
    )

    token = "machine.heavy.token"
    scope = _heavy_scope(token)

    status = await _drive_middleware(scope)
    assert status == 204
    assert scope["state"][auth0_middleware._VERIFIED_TOKEN_KIND_STATE] == "machine"

    request = Request(scope, _receive)
    try:
        principal = await auth0_middleware.get_current_principal(request, _credentials(token))
    finally:
        clear_context()

    assert principal.principal_kind == "service"
    assert (
        principal.user_id
        == PrincipalRef(
            provider="auth0",
            issuer="https://agentflow.example.com",
            subject="svc-client@clients",
            kind="service",
        ).user_id
    )
    assert principal.credential_identity.subject == "svc-client@clients"
    assert spies.calls == {"user": 0, "machine": 1, "auth_service": 0}


@pytest.mark.protected_behavior("security-0226")
async def test_auth_service_token_verified_exactly_once_across_middleware_and_principal(monkeypatch):
    from framework.context.tool_context import clear_context

    _patch_tenant_binding(monkeypatch)
    monkeypatch.setattr(rate_limit, "get_shared_redis", _no_redis)
    monkeypatch.setattr(auth0_middleware.settings, "AUTH_SERVICE_ISSUER", "https://auth.example.com/")

    spies = _VerifierSpies()
    auth_service_claims = {
        "iss": "https://auth.example.com/",
        "sub": "auth0|user-1",
        "token_use": "user_exchange",
        "tenant": "tenant-good",
        "name": "User Name",
    }
    spies.install(
        monkeypatch,
        auth_service_claims=auth_service_claims,
        unverified_claims={"iss": "https://auth.example.com/", "sub": "auth0|user-1"},
    )

    token = "auth-service.heavy.token"
    scope = _heavy_scope(token)

    status = await _drive_middleware(scope)
    assert status == 204
    assert scope["state"][auth0_middleware._VERIFIED_TOKEN_KIND_STATE] == "auth_service"

    request = Request(scope, _receive)
    try:
        principal = await auth0_middleware.get_current_principal(request, _credentials(token))
    finally:
        clear_context()

    assert principal.principal_kind == "human"
    assert (
        principal.user_id
        == PrincipalRef(
            provider="agentflow-auth",
            issuer="https://auth.example.com",
            subject="auth0|user-1",
            kind="human",
        ).user_id
    )
    assert principal.tenant_name == "tenant-good"
    assert spies.calls == {"user": 0, "machine": 0, "auth_service": 1}


@pytest.mark.protected_behavior("security-0233")
async def test_user_token_verified_exactly_once_with_get_current_user(monkeypatch):
    """Heavy routes use ``get_current_user``; it must reuse the cached verify."""
    from framework.context.tool_context import clear_context

    _patch_tenant_binding(monkeypatch)
    monkeypatch.setattr(rate_limit, "get_shared_redis", _no_redis)
    monkeypatch.setattr(
        auth0_middleware.settings,
        "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES",
        "https://agentflow.example.com/|https://api.useagentflow.co",
    )

    spies = _VerifierSpies()
    user_claims = {
        "iss": "https://agentflow.example.com/",
        "sub": "auth0|user-1",
        "email": "user@example.com",
        "name": "User Name",
        f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
    }
    spies.install(monkeypatch, user_claims=user_claims)

    token = "user.heavy.token"
    scope = _heavy_scope(token)

    assert await _drive_middleware(scope) == 204

    request = Request(scope, _receive)
    try:
        principal = await auth0_middleware.get_current_user(request, _credentials(token))
    finally:
        clear_context()

    assert principal.principal_kind == "human"
    assert (
        principal.user_id
        == PrincipalRef(
            provider="auth0",
            issuer="https://agentflow.example.com",
            subject="auth0|user-1",
            kind="human",
        ).user_id
    )
    assert spies.calls == {"user": 1, "machine": 0, "auth_service": 0}


@pytest.mark.protected_behavior("security-0228")
async def test_dependency_token_differs_from_cache_verifies_fresh(monkeypatch):
    """A cache entry is reused ONLY for the byte-for-byte identical token."""
    from framework.context.tool_context import clear_context

    _patch_tenant_binding(monkeypatch)
    monkeypatch.setattr(
        auth0_middleware.settings,
        "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES",
        "https://agentflow.example.com/|https://api.useagentflow.co",
    )

    spies = _VerifierSpies()
    user_claims = {
        "iss": "https://agentflow.example.com/",
        "sub": "auth0|user-1",
        "name": "User Name",
        f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
    }
    spies.install(monkeypatch, user_claims=user_claims)

    # Pre-seed the request-scoped cache for a DIFFERENT token.
    scope: dict[str, object] = {
        "type": "http",
        "headers": [],
        "state": {
            auth0_middleware._VERIFIED_TOKEN_STATE: "some.other.token",
            auth0_middleware._VERIFIED_TOKEN_KIND_STATE: "machine",
            auth0_middleware._VERIFIED_TOKEN_CLAIMS_STATE: {"sub": "stale@clients"},
        },
    }
    request = Request(scope, _receive)

    token = "user.real.token"
    try:
        principal = await auth0_middleware.get_current_principal(request, _credentials(token))
    finally:
        clear_context()

    # The stale machine entry is ignored; a fresh user verification runs.
    assert principal.principal_kind == "human"
    assert (
        principal.user_id
        == PrincipalRef(
            provider="auth0",
            issuer="https://agentflow.example.com",
            subject="auth0|user-1",
            kind="human",
        ).user_id
    )
    assert spies.calls == {"user": 1, "machine": 0, "auth_service": 0}
    # Cache now reflects the freshly verified token.
    assert scope["state"][auth0_middleware._VERIFIED_TOKEN_STATE] == token
    assert scope["state"][auth0_middleware._VERIFIED_TOKEN_KIND_STATE] == "user"


@pytest.mark.protected_behavior("security-0231")
async def test_non_heavy_route_dependency_verifies_once_on_cache_miss(monkeypatch):
    """No middleware ran (no cache) → the dependency verifies exactly once."""
    from framework.context.tool_context import clear_context

    _patch_tenant_binding(monkeypatch)
    monkeypatch.setattr(
        auth0_middleware.settings,
        "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES",
        "https://agentflow.example.com/|https://api.useagentflow.co",
    )

    spies = _VerifierSpies()
    user_claims = {
        "iss": "https://agentflow.example.com/",
        "sub": "auth0|user-1",
        "name": "User Name",
        f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
    }
    spies.install(monkeypatch, user_claims=user_claims)

    # Fresh scope with no pre-populated state (mimics a non-heavy route).
    request = Request({"type": "http", "headers": []}, _receive)
    token = "user.token"
    try:
        principal = await auth0_middleware.get_current_principal(request, _credentials(token))
    finally:
        clear_context()

    assert principal.principal_kind == "human"
    assert spies.calls == {"user": 1, "machine": 0, "auth_service": 0}


@pytest.mark.protected_behavior("security-0229")
async def test_forged_token_cannot_mint_bucket_and_dependency_still_401s(monkeypatch):
    """A token whose signature cannot be verified buckets on the peer IP (no
    spoofed tenant) AND is rejected by the dependency. The #386 guarantee holds:
    nothing the limiter wrote can turn an unverifiable token into a principal."""
    from framework.context.tool_context import clear_context

    _patch_tenant_binding(monkeypatch)
    monkeypatch.setattr(rate_limit, "get_shared_redis", _no_redis)
    monkeypatch.setattr(
        auth0_middleware.settings,
        "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES",
        "https://agentflow.example.com/|https://api.useagentflow.co",
    )

    spies = _VerifierSpies()
    # All verifiers reject (None claims → raise) — an unverifiable/forged token.
    spies.install(monkeypatch)

    token = "forged.tenant.token"
    scope = _heavy_scope(token)

    # Limiter buckets on the peer IP, never on a forged tenant claim.
    request = Request(scope, _receive)
    identity = await rate_limit._bucket_identity(request)
    assert identity == "ip:203.0.113.7"
    # Failed verification is NEVER cached as success.
    assert getattr(request.state, auth0_middleware._VERIFIED_TOKEN_STATE, None) is None

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_principal(request, _credentials(token))
    clear_context()
    assert exc_info.value.status_code == 401


@pytest.mark.protected_behavior("security-0234")
@pytest.mark.parametrize(
    "token",
    [
        "not.a.jwt",
        "garbage",
        "a.b.c",
        "eyJhbGciOiJSUzI1NiJ9.bm90anNvbg.sig",  # valid header, non-JSON payload segment
        "!!!.@@@.###",  # non-base64 segments
        "",
        "   ",
    ],
)
async def test_verified_tenant_from_token_never_raises_on_malformed_token(monkeypatch, token):
    """``verified_tenant_from_token`` is contracted best-effort and ``raises
    nothing``: it runs in the pre-auth heavy-route limiter, so any escaping
    exception would 500 the request before the FastAPI auth dependency. Drive the
    REAL (un-stubbed) verifier stack with a configured trusted issuer so a
    malformed token routes into ``_verify_user_token`` rather than being
    short-circuited, and pin that every undecodable/garbage token resolves to
    ``None`` with no raise (falling back to the non-spoofable IP identity)."""
    _patch_tenant_binding(monkeypatch)
    monkeypatch.setattr(
        auth0_middleware.settings,
        "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES",
        "https://agentflow.example.com/|https://api.useagentflow.co",
    )

    request = Request(_heavy_scope(token), _receive)
    assert await auth0_middleware.verified_tenant_from_token(request, token) is None
    # A failed/undecodable verification is never cached as a success.
    assert getattr(request.state, auth0_middleware._VERIFIED_TOKEN_STATE, None) is None


@pytest.mark.protected_behavior("security-0227")
async def test_bucket_identity_uses_cached_verified_tenant(monkeypatch):
    """Bucket identity is unchanged: a verified token still buckets on tenant."""
    monkeypatch.setattr(
        auth0_middleware.settings,
        "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES",
        "https://agentflow.example.com/|https://api.useagentflow.co",
    )
    spies = _VerifierSpies()
    user_claims = {
        "iss": "https://agentflow.example.com/",
        "sub": "auth0|user-1",
        f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
    }
    spies.install(monkeypatch, user_claims=user_claims)

    request = Request(_heavy_scope("user.token"), _receive)
    assert await rate_limit._bucket_identity(request) == "tenant:tenant-good"
    assert spies.calls["user"] == 1
