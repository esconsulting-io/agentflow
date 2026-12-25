"""Call the AgentFlow ASGI app as an explicit principal, without leaking dependency overrides.

Tests that drive the global app (``app.asgi.app``) authenticate through these fixtures instead of the
process-wide ``DEV_AUTH_BYPASS`` or hand-written ``app.dependency_overrides[...] = ...`` assignments:

- ``api_client(principal=...)`` returns an ``httpx.AsyncClient`` over the app whose every request
  authenticates as ``principal``. Several clients with different principals can interleave in one test.
- ``act_as(principal)`` makes ``principal`` the caller of any request that does not come from an
  ``api_client`` (a sync ``TestClient``, or code that builds its own transport).
- ``authenticated_client(principal)`` is the same client as a context manager, for module helpers that make one
  request as a principal outside a fixture.
- ``app_dependency_overrides`` replaces any other app dependency for the test.
- ``admin_principal`` is a signed tenant admin (``agentflow:admin`` scope), not the dev-bypass user.

Every fixture restores ``app.dependency_overrides`` to the state it found, and the root conftest restores
it after every test as a backstop.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
import os
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
import pytest

if TYPE_CHECKING:
    from fastapi import FastAPI

    from agentflow_core.identity.principal import AuthenticatedPrincipal

# The root conftest loads this module as a plugin before ``pytest_configure`` provisions the session database,
# so application modules (and the settings they read at import) are imported inside the fixtures only.

_UNSET: Any = object()
# (principal, bind_tenant) for the request an ``api_client`` client is sending.
_client_caller: ContextVar[tuple[AuthenticatedPrincipal | None, bool] | None] = ContextVar(
    "api_client_caller", default=None
)


def _global_app() -> FastAPI:
    from agentflow_core.app.asgi import app

    return app


@contextmanager
def restored_dependency_overrides(app: FastAPI) -> Iterator[dict[Callable[..., Any], Callable[..., Any]]]:
    """Yield ``app.dependency_overrides`` and put back exactly what it held on exit."""
    snapshot = dict(app.dependency_overrides)
    try:
        yield app.dependency_overrides
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(snapshot)


class _PrincipalOverride:
    """Answers the app's authentication dependencies with the principal chosen for the current request."""

    def __init__(self) -> None:
        self.default: AuthenticatedPrincipal | None = None

    def _caller(self) -> tuple[AuthenticatedPrincipal | None, bool]:
        caller = _client_caller.get()
        return caller if caller is not None else (self.default, False)

    def _admitted(self) -> AuthenticatedPrincipal | None:
        principal, bind_tenant = self._caller()
        if principal is not None and bind_tenant and principal.tenant_name:
            # The real dependency binds the principal's tenant before the endpoint runs.
            from agentflow_core.database.connection import set_current_tenant

            set_current_tenant(principal.tenant_name)
        return principal

    async def required(self) -> AuthenticatedPrincipal:
        principal = self._admitted()
        if principal is None:
            raise HTTPException(status_code=401, detail="Authentication required")
        return principal

    async def optional(self) -> AuthenticatedPrincipal | None:
        return self._admitted()


class _PrincipalClient(AsyncClient):
    """An ``AsyncClient`` that authenticates every request it sends as one principal."""

    def __init__(self, *, principal: AuthenticatedPrincipal | None, bind_tenant: bool, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.principal = principal
        self._caller = (principal, bind_tenant)

    async def send(self, request, **kwargs):  # type: ignore[override]
        token = _client_caller.set(self._caller)
        try:
            return await super().send(request, **kwargs)
        finally:
            _client_caller.reset(token)


@contextmanager
def _authenticated_app(app: FastAPI) -> Iterator[_PrincipalOverride]:
    from agentflow_core.app.middleware.auth import get_current_principal, get_current_user, get_optional_user

    override = _PrincipalOverride()
    with restored_dependency_overrides(app) as overrides:
        overrides[get_current_user] = override.required
        overrides[get_current_principal] = override.required
        overrides[get_optional_user] = override.optional
        yield override


def _tenant_principal(subject: str, email: str, *, admin: bool) -> AuthenticatedPrincipal:
    from agentflow_core.identity.authorization import TENANT_ADMIN_SCOPE
    from tests.fixtures.principals import authenticated_principal_fixture

    return authenticated_principal_fixture(
        user_id=subject,
        email=email,
        tenant_name=os.environ.get("TENANT") or "test-tenant",
        token_scopes=(TENANT_ADMIN_SCOPE,) if admin else (),
    )


@asynccontextmanager
async def authenticated_client(
    principal: AuthenticatedPrincipal | None,
    *,
    bind_tenant: bool = False,
    raise_app_exceptions: bool = True,
    base_url: str = "http://test",
    **kwargs: Any,
) -> AsyncIterator[AsyncClient]:
    """An ``AsyncClient`` over the app acting as ``principal`` inside the block; overrides restored on exit."""
    app = _global_app()
    with _authenticated_app(app):
        transport = ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions)
        async with _PrincipalClient(
            principal=principal, bind_tenant=bind_tenant, transport=transport, base_url=base_url, **kwargs
        ) as client:
            yield client


@pytest.fixture
def admin_principal() -> AuthenticatedPrincipal:
    """A tenant admin by signed scope, in the session's tenant."""
    return _tenant_principal("auth0|test-tenant-admin", "tenant-admin@example.com", admin=True)


@pytest.fixture
def member_principal() -> AuthenticatedPrincipal:
    """An authenticated tenant member without the admin scope, in the session's tenant."""
    return _tenant_principal("auth0|test-tenant-member", "tenant-member@example.com", admin=False)


@pytest.fixture
def app_dependency_overrides() -> Iterator[dict[Callable[..., Any], Callable[..., Any]]]:
    """The global app's ``dependency_overrides`` for this test; restored when it ends."""
    with restored_dependency_overrides(_global_app()) as overrides:
        yield overrides


@pytest.fixture
def _principal_override() -> Iterator[_PrincipalOverride]:
    """One authentication override per test, shared by ``act_as`` and ``api_client``."""
    with _authenticated_app(_global_app()) as override:
        yield override


@pytest.fixture
def act_as(_principal_override: _PrincipalOverride) -> Callable[[AuthenticatedPrincipal | None], None]:
    """``act_as(principal)`` authenticates requests made outside ``api_client`` (``None`` = anonymous)."""

    def _act_as(principal: AuthenticatedPrincipal | None) -> None:
        _principal_override.default = principal

    return _act_as


@pytest.fixture
async def api_client(_principal_override: _PrincipalOverride) -> AsyncIterator[Callable[..., AsyncClient]]:
    """``api_client(principal=...)`` returns an ``AsyncClient`` over the app acting as ``principal``.

    ``principal=None`` sends anonymous requests, which the overridden dependencies reject with 401 as
    the real ones do. ``bind_tenant=True`` binds the principal's tenant per request like the real
    dependency. Clients close and the overrides are restored when the test ends.
    """
    app = _global_app()
    clients: list[AsyncClient] = []

    def _factory(
        principal: AuthenticatedPrincipal | None = _UNSET,
        *,
        bind_tenant: bool = False,
        base_url: str = "http://test",
        **kwargs: Any,
    ) -> AsyncClient:
        if principal is _UNSET:
            raise TypeError("api_client() needs principal=...; pass principal=None for an anonymous client")
        client = _PrincipalClient(
            principal=principal,
            bind_tenant=bind_tenant,
            transport=ASGITransport(app=app),
            base_url=base_url,
            **kwargs,
        )
        clients.append(client)
        return client

    try:
        yield _factory
    finally:
        for client in clients:
            await client.aclose()
