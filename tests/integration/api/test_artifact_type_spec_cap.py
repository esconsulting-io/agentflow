"""An authored artifact type's teaching body is required and capped where it is produced.

``load_artifact_spec`` serves the tag contract whole, so the artifact-type API
refuses a missing, blank or over-long body with 422, and the loader refuses a
legacy row that predates the cap instead of serving a truncated contract. Real
endpoints (``POST /api/v1/artifact-types``, ``PATCH /api/v1/artifact-types/{artifact_type_id}``) on a disposable,
bootstrapped tenant; the loader runs through ``Tool.run``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Any

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio

from app.asgi import app
from app.middleware.auth0_middleware import get_current_user
from framework.artifacts.specs import MAX_ARTIFACT_SPEC_BODY_CHARS
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.tools.background_children import BackgroundChildren, background_children

pytestmark = [pytest.mark.integration]


@pytest_asyncio.fixture
async def children(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[..., Any]]:
    async with background_children(monkeypatch) as start:
        yield start


@pytest_asyncio.fixture
async def admin(children) -> AsyncIterator[tuple[BackgroundChildren, AsyncClient]]:
    harness: BackgroundChildren = await children(lambda _call: ["unused"])
    app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id="artifact-type-admin",
        tenant_name=harness.tenant,
        principal_type="user",
        token_scopes=["agentflow:admin"],
        raw_token=None,
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield harness, client
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def _create(name: str, **body: Any) -> dict[str, Any]:
    return {"name": name, "description": "A fixture type.", "label": "Fixture", **body}


async def test_the_api_refuses_a_missing_blank_or_oversize_teaching_body(admin) -> None:
    """Fails when an authored type can be created or updated with a body load_artifact_spec could not serve whole."""
    harness, client = admin
    for payload in (
        _create("no_body"),
        _create("blank_body", body="   "),
        _create("huge_body", body="x" * (MAX_ARTIFACT_SPEC_BODY_CHARS + 1)),
    ):
        response = await client.post("/api/v1/artifact-types", json=payload)
        assert response.status_code == 422, (payload["name"], response.text)
    stored = (await harness.execute("SELECT name FROM artifacts WHERE name LIKE '%_body'")).scalars().all()
    assert stored == []

    at_limit = "x" * MAX_ARTIFACT_SPEC_BODY_CHARS
    created = await client.post("/api/v1/artifact-types", json=_create("at_limit", body=at_limit))
    assert created.status_code == 201, created.text
    assert created.json()["body"] == at_limit
    too_long = await client.patch(f"/api/v1/artifact-types/{created.json()['id']}", json={"body": at_limit + "x"})
    assert too_long.status_code == 422
    (body,) = (await harness.execute("SELECT body FROM artifacts WHERE name = 'at_limit'")).scalars().all()
    assert body == at_limit


async def test_a_legacy_oversize_spec_is_refused_not_truncated(admin) -> None:
    """Fails when the loader serves a pre-cap body that cannot enter history whole."""
    harness, _client = admin
    await harness.execute(
        "UPDATE artifacts SET body = repeat('x', :size) WHERE name = 'report'",
        {"size": MAX_ARTIFACT_SPEC_BODY_CHARS + 1},
    )
    outcome = await harness.run_tool("load_artifact_spec", {"name": "report"}, harness.runtime())
    error = outcome.failed("ARTIFACT_SPEC_INVALID")
    assert error["error_message"] == "Artifact type 'report' has no loadable spec; do not emit it."
