"""Integration contract for the ``PUT /wiki/page`` 409 error codes on a disposable tenant database.

Requests go through the production wiki router and service; only the personal-scope dependency is replaced, by the
unpartitioned context it resolves to when runtime scope partitioning is off.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio

from app.endpoints import wiki
from app.endpoints.personal_scope import PersonalResourceContext, get_personal_resource_context
from framework.database.connection import tenant_context
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.tools.memory_wiki_harness import Tenant

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="module"),
]


@pytest_asyncio.fixture(loop_scope="module")
async def client(tenant: Tenant) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    app.include_router(wiki.router, prefix="/api/v1")
    principal = authenticated_principal_fixture(user_id=tenant.user_id, tenant_name=tenant.name)
    app.dependency_overrides[get_personal_resource_context] = lambda: PersonalResourceContext(
        principal=principal, scope_partition_key=None
    )
    async with (
        tenant_context(tenant.name),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http,
    ):
        yield http


async def test_creating_a_page_at_an_occupied_path_is_wiki_page_exists(tenant: Tenant, client: AsyncClient) -> None:
    """Fails when a create (no expected_updated_at) at a path that already holds a page is reported as a stale-version
    conflict instead of ``wiki_page_exists``, or when it changes the live page."""
    await tenant.seed_page("notes/plan.md", "# Plan\nOriginal")
    live = await tenant.page("notes/plan.md")

    response = await client.put("/api/v1/wiki/page", json={"path": "notes/plan.md", "content": "# Plan\nNew"})

    assert response.status_code == 409, response.text
    assert response.headers["X-AgentFlow-Error-Code"] == "wiki_page_exists"
    assert response.json()["detail"]["error_code"] == "wiki_page_exists"
    assert response.json()["detail"]["path"] == "notes/plan.md"
    assert response.json()["detail"]["operation"] == "save"
    assert await tenant.page("notes/plan.md") == live


async def test_saving_with_a_stale_version_is_wiki_page_conflict(tenant: Tenant, client: AsyncClient) -> None:
    """Fails when a replace carrying an outdated expected_updated_at is not reported as ``wiki_page_conflict``, or when
    it changes the live page."""
    seeded = await tenant.seed_page("notes/plan.md", "# Plan\nOriginal")
    current = await client.put(
        "/api/v1/wiki/page",
        json={
            "path": "notes/plan.md",
            "content": "# Plan\nRewritten",
            "expected_updated_at": seeded["updated_at"].isoformat(),
        },
    )
    assert current.status_code == 200, current.text
    live = await tenant.page("notes/plan.md")

    response = await client.put(
        "/api/v1/wiki/page",
        json={
            "path": "notes/plan.md",
            "content": "# Plan\nStale",
            "expected_updated_at": seeded["updated_at"].isoformat(),
        },
    )

    assert response.status_code == 409, response.text
    assert response.headers["X-AgentFlow-Error-Code"] == "wiki_page_conflict"
    assert response.json()["detail"]["error_code"] == "wiki_page_conflict"
    assert response.json()["detail"]["operation"] == "save"
    assert await tenant.page("notes/plan.md") == live
