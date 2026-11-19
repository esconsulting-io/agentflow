"""Catalog scope comes from provider verification or a frozen runtime session."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

from fastapi import Request
import pytest

from app.endpoints import catalog_scope
from framework.context.tool_context import get_auth_principal
from framework.plugins.contracts import ScopeOption, ScopePath, ScopeRef
from framework.services.catalog_scope_policy import can_manage_catalog_owner, can_read_catalog_owner
from tests.fixtures.principals import authenticated_principal_fixture


@pytest.mark.asyncio
async def test_unrelated_value_error_is_not_reported_as_an_invalid_scope():
    with pytest.raises(ValueError, match="body contract failed"):
        async with asynccontextmanager(catalog_scope.catalog_write_error_boundary)():
            raise ValueError("body contract failed")


def test_legacy_catalog_management_uses_verified_ancestry_without_provider_specific_scope_names():
    root = {"provider": "generic", "scopeType": "workspace", "scopeId": "root"}
    child = {"provider": "generic", "scopeType": "team", "scopeId": "child"}
    for path, can_manage in [((), True), ((root,), True), ((root, child), False)]:
        principal = authenticated_principal_fixture(
            user_id="catalog-admin", tenant_name="tenant-a", runtime_provider="generic", runtime_scope_path=path
        )
        assert can_read_catalog_owner(None, principal)
        assert can_manage_catalog_owner(None, principal) is can_manage


@pytest.mark.asyncio
async def test_browser_selection_binds_only_the_provider_verified_path(monkeypatch):
    owner = ScopeRef(provider="external", scope_type="hq", scope_id="verified-owner")
    selection = AsyncMock(return_value=("external", ScopePath(segments=(ScopeOption(ref=owner, display_name="HQ"),))))
    monkeypatch.setattr(catalog_scope, "resolve_verified_scope_selection", selection)
    principal = authenticated_principal_fixture(user_id="catalog-admin", tenant_name="tenant-a")
    request = Request({"type": "http", "headers": [(b"x-agentflow-scope-id", b"untrusted-input")]})
    bound = await catalog_scope.bind_catalog_scope(request, principal)
    selection.assert_awaited_once_with(request, principal, scope_label="Resource catalog")
    assert get_auth_principal() == bound
    assert can_read_catalog_owner(owner)
    assert can_manage_catalog_owner(owner)
    assert not can_read_catalog_owner(ScopeRef(provider="external", scope_type="hq", scope_id="untrusted-input"))


@pytest.mark.asyncio
async def test_runtime_session_cannot_replace_frozen_owner_path_with_browser_headers(monkeypatch):
    owner = ScopeRef(provider="external", scope_type="hq", scope_id="signed-owner")
    principal = authenticated_principal_fixture(
        user_id="catalog-member",
        tenant_name="tenant-a",
        token_use="runtime_session",
        runtime_provider="external",
        runtime_scope_path=({"provider": "external", "scopeType": "hq", "scopeId": owner.scope_id},),
    )
    selection = AsyncMock(side_effect=AssertionError("Runtime sessions must retain their signed scope"))
    monkeypatch.setattr(catalog_scope, "resolve_verified_scope_selection", selection)
    request = Request({"type": "http", "headers": [(b"x-agentflow-scope-id", b"untrusted-input")]})
    assert await catalog_scope.bind_catalog_scope(request, principal) is principal
    assert can_read_catalog_owner(owner)
    assert not can_read_catalog_owner(ScopeRef(provider="external", scope_type="hq", scope_id="untrusted-input"))
    selection.assert_not_awaited()
