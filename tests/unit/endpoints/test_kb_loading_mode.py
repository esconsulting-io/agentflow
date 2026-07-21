"""Knowledge-base authorization selects the correct runtime loading mode."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from app.endpoints.knowledge_bases import helpers
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("write", "include_unavailable", "load_source"),
    [
        (False, False, False),
        (True, True, True),
    ],
)
async def test_authorized_kb_loading_mode_is_explicit(
    monkeypatch: pytest.MonkeyPatch,
    *,
    write: bool,
    include_unavailable: bool,
    load_source: bool,
) -> None:
    user_id = canonical_test_user_id("auth0|kb-owner")
    principal = authenticated_principal_fixture(user_id=user_id, tenant_name="tenant-a")
    kb = SimpleNamespace(created_by_user_id=user_id, is_public=False, available=True)
    load = AsyncMock(return_value=kb)
    monkeypatch.setattr(helpers, "_is_tenant_admin", AsyncMock(return_value=False))
    monkeypatch.setattr(helpers, "get_kb_from_database", load)

    result = await helpers.get_authorized_kb_from_database("kb-id", principal, write=write)

    assert result is kb
    assert load.await_args == call(
        "kb-id",
        include_unavailable=include_unavailable,
        load_source=load_source,
    )
