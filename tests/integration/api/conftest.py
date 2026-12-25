"""HTTP clients for the integration API tests: the full ASGI app with the auth dependencies overridden.

Overrides go through ``app_dependency_overrides`` (tests/fixtures/api_client.py), which restores them when the test
ends.
"""

from collections.abc import AsyncIterator, Callable, Iterator
import os
from typing import Any

from httpx import ASGITransport, AsyncClient
import pytest

from agentflow_core.app.asgi import app
from agentflow_core.app.middleware.auth import get_current_principal, get_current_user
from agentflow_core.database.connection import close_database, set_current_tenant
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

DependencyOverrides = dict[Callable[..., Any], Callable[..., Any]]


@pytest.fixture
async def contract_client() -> AsyncIterator[AsyncClient]:
    """An app client on the session tenant with a fresh database instance; tests set the caller themselves."""
    set_current_tenant(os.environ["TENANT"])
    await close_database()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http_client:
            yield http_client
    finally:
        await close_database()
        set_current_tenant(None)


@pytest.fixture
def admin_client(app_dependency_overrides: DependencyOverrides) -> Iterator[AsyncClient]:
    """A client whose caller is a tenant admin (signed ``agentflow:admin`` scope) on the session tenant."""
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|tenant-admin"),
        email="admin@example.com",
        tenant_name=os.environ["TENANT"],
        principal_type="user",
        token_scopes=["agentflow:admin"],
    )
    app_dependency_overrides[get_current_user] = lambda: principal
    app_dependency_overrides[get_current_principal] = lambda: principal
    yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.fixture
def authed_client(app_dependency_overrides: DependencyOverrides) -> Iterator[AsyncClient]:
    """A client whose Auth0 user is a tenant admin (signed ``agentflow:admin`` scope) on the session tenant."""
    app_dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|tenant-admin"),
        email="admin@example.com",
        tenant_name=os.environ["TENANT"],
        token_scopes=["agentflow:admin"],
    )
    yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.fixture
def non_admin_client(app_dependency_overrides: DependencyOverrides) -> Iterator[AsyncClient]:
    """A client whose Auth0 user is a non-admin viewer on the session tenant."""
    app_dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|viewer"),
        email="viewer@example.com",
        tenant_name=os.environ["TENANT"],
        token_scopes=[],
    )
    yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
