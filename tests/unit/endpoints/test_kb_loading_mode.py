"""Knowledge-base authorization selects the correct runtime loading mode."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, call

from fastapi import HTTPException
import pytest

from app.endpoints.knowledge_bases import helpers
from app.middleware.auth0_middleware import RUNTIME_SESSION_TOKEN_USE
from framework.plugins.contracts import ScopeRef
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

    result = await helpers.get_authorized_kb_from_database("kb-id", principal, request=None, write=write)

    assert result is kb
    assert load.await_args == call(
        "kb-id",
        include_unavailable=include_unavailable,
        load_source=False,
    )


@pytest.mark.asyncio
async def test_scoped_off_kb_is_denied_before_direct_file_or_document_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = canonical_test_user_id("auth0|kb-owner")
    principal = authenticated_principal_fixture(user_id=user_id, tenant_name="tenant-a").model_copy(
        update={
            "runtime_provider": "external",
            "token_use": RUNTIME_SESSION_TOKEN_USE,
            "runtime_scope_path": ({"provider": "external", "scopeType": "account", "scopeId": "athens"},),
            "runtime_context": {
                "effectiveConfigDetail": {
                    "resourceDecisions": [
                        {
                            "version": "v1",
                            "resource_type": "knowledge_base",
                            "resource_id": "kb-id",
                            "strategy": "catalog",
                            "binding_action": "remove",
                            "enabled": False,
                            "scope_type": "hq",
                            "scope_id": "hq-1",
                            "registered": True,
                        }
                    ]
                }
            },
        }
    )
    kb = SimpleNamespace(
        id="kb-id",
        name="Knowledge",
        created_by_user_id=user_id,
        is_public=False,
        available=True,
        owner_scope=ScopeRef(provider="external", scope_type="account", scope_id="athens"),
    )
    monkeypatch.setattr(helpers, "_is_tenant_admin", AsyncMock(return_value=False))
    monkeypatch.setattr(helpers, "get_kb_from_database", AsyncMock(return_value=kb))

    with pytest.raises(HTTPException) as exc_info:
        await helpers.get_authorized_kb_from_database("kb-id", principal, request=None)

    assert exc_info.value.status_code == 404


_PREFLIGHT_KB_ID = "6b0c5f0e-6a43-4f37-9f8d-2b7f2c1d9e41"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["available", "unavailable", "foreign", "missing"])
async def test_chat_kb_preflight_checks_access_without_initializing_source(monkeypatch, state):
    """A source outage must reach retrieval, while metadata access denials remain 404."""
    from app.endpoints.knowledge_base_scope import resolve_agent_knowledge_base_scope

    user_id = canonical_test_user_id("auth0|kb-owner")
    principal = authenticated_principal_fixture(user_id=user_id, tenant_name="tenant-a")
    kb = SimpleNamespace(
        id=_PREFLIGHT_KB_ID,
        name="Knowledge",
        available=state != "unavailable",
        created_by_user_id=user_id if state != "foreign" else "another-owner",
        is_public=False,
    )
    monkeypatch.setattr(helpers, "_is_tenant_admin", AsyncMock(return_value=False))
    monkeypatch.setattr(
        helpers,
        "load_knowledge_base_without_initialization",
        AsyncMock(return_value=None if state == "missing" else kb),
    )
    source_load = AsyncMock(side_effect=RuntimeError("source unavailable"))
    monkeypatch.setattr(helpers, "get_kb_from_database", source_load)
    # Assignment visibility is projected in SQL first; this test covers the per-KB metadata check after it.
    monkeypatch.setattr(
        "app.endpoints.knowledge_base_scope.visible_knowledge_base_ids",
        AsyncMock(side_effect=lambda _request, _user, kb_ids, **_kwargs: kb_ids),
    )
    db = SimpleNamespace(get_knowledge_bases=AsyncMock(return_value=[_PREFLIGHT_KB_ID]))
    arguments = {
        "db": db,
        "agent_db_id": "agent-id",
        "agent_name": "Knowledge",
        "requested_kb_ids": [_PREFLIGHT_KB_ID],
        "current_user": principal,
    }
    if state == "available":
        assert await resolve_agent_knowledge_base_scope(**arguments) == [_PREFLIGHT_KB_ID]
    else:
        with pytest.raises(HTTPException) as exc:
            await resolve_agent_knowledge_base_scope(**arguments)
        assert exc.value.status_code == 404
    source_load.assert_not_awaited()
