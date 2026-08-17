"""Knowledge-base authorization selects the correct runtime loading mode."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from app.endpoints.knowledge_bases import helpers
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("write", "include_unavailable"),
    [
        (False, False),
        (True, True),
    ],
)
async def test_authorized_kb_loading_never_loads_sources(
    monkeypatch: pytest.MonkeyPatch,
    *,
    write: bool,
    include_unavailable: bool,
) -> None:
    """Both read and write authorization use the runtime (connection-only) load.

    A source-loading write path made every write-authorized request re-chunk
    and re-embed from local staging whenever the KB's cache fingerprint had
    changed — synchronous cost inside PUT/update-files/reindex handlers and a
    dependency on staging files existing on the serving replica. Mutating
    operations construct their own sources instead.
    """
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
        load_source=False,
    )
