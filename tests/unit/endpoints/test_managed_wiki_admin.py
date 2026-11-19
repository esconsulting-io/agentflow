from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from app.endpoints import wiki
from framework.plugins.contracts import PluginProviderUnavailableError, ScopeRef
from framework.wiki.managed_wiki_service import ManagedWikiPageData

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _target() -> wiki.ManagedWikiAdminTargetRequest:
    return wiki.ManagedWikiAdminTargetRequest(
        provider_id="external",
        scope={"scope_type": "account", "scope_id": "athens"},
        path=[
            {"scope_type": "product", "scope_id": "product-1"},
            {"scope_type": "hq", "scope_id": "hq-1"},
            {"scope_type": "account", "scope_id": "athens"},
        ],
    )


def _page(*, owner_scope_type: str = "account", owner_scope_id: str = "athens") -> ManagedWikiPageData:
    now = datetime(2026, 8, 12)
    return ManagedWikiPageData(
        id="00000000-0000-4000-8000-000000000123",
        provider="external",
        owner_scope_type=owner_scope_type,
        owner_scope_id=owner_scope_id,
        path="operations/playbook.md",
        content="# Playbook",
        status="published",
        created_by_user_id="admin-1",
        created_at=now,
        updated_at=now,
    )


@pytest.mark.asyncio
async def test_managed_wiki_write_uses_verified_leaf_and_creates_default_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolved_path = (
        ScopeRef(provider="external", scope_type="product", scope_id="product-1"),
        ScopeRef(provider="external", scope_type="hq", scope_id="hq-1"),
        ScopeRef(provider="external", scope_type="account", scope_id="athens"),
    )
    resolve = AsyncMock(return_value=resolved_path)
    upsert_page = AsyncMock(return_value=_page())
    monkeypatch.setattr(wiki, "_managed_admin_path", resolve)
    monkeypatch.setattr(wiki, "upsert_managed_wiki_page", upsert_page)
    bindings = SimpleNamespace(
        list_bindings=AsyncMock(return_value=[]),
        upsert_binding=AsyncMock(return_value=SimpleNamespace()),
    )

    response = await wiki.put_managed_wiki_page_endpoint(
        wiki.ManagedWikiPageWriteRequest(
            target=_target(),
            page_path="operations/playbook.md",
            content="# Playbook",
            status="published",
        ),
        current_user=SimpleNamespace(user_id="admin-1"),
        binding_service=bindings,
    )

    assert response.owner_scope_id == "athens"
    upsert_page.assert_awaited_once_with(
        provider="external",
        owner_scope_type="account",
        owner_scope_id="athens",
        path="operations/playbook.md",
        content="# Playbook",
        status="published",
        actor_user_id="admin-1",
    )
    bindings.upsert_binding.assert_awaited_once_with(
        provider="external",
        scope_type="account",
        scope_id="athens",
        resource_type="wiki",
        resource_id="00000000-0000-4000-8000-000000000123",
        binding_action="add",
        binding_document={},
        inheritance_policy="inherit",
        included_external_scope_ids=[],
        excluded_external_scope_ids=[],
    )


@pytest.mark.asyncio
async def test_managed_wiki_write_preserves_existing_remove_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        wiki,
        "_managed_admin_path",
        AsyncMock(return_value=(ScopeRef(provider="external", scope_type="hq", scope_id="hq-1"),)),
    )
    monkeypatch.setattr(
        wiki,
        "upsert_managed_wiki_page",
        AsyncMock(return_value=_page(owner_scope_type="hq", owner_scope_id="hq-1")),
    )
    bindings = SimpleNamespace(
        list_bindings=AsyncMock(return_value=[SimpleNamespace(binding_action="remove")]),
        upsert_binding=AsyncMock(),
    )

    await wiki.put_managed_wiki_page_endpoint(
        wiki.ManagedWikiPageWriteRequest(
            target=_target(),
            page_path="operations/playbook.md",
            content="# Playbook",
            status="published",
        ),
        current_user=SimpleNamespace(user_id="admin-1"),
        binding_service=bindings,
    )

    bindings.upsert_binding.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["page", "binding"])
@pytest.mark.parametrize(
    "error_type,diagnostic,expected_status,detail",
    [
        (
            PluginProviderUnavailableError,
            "private provider diagnostic",
            503,
            "Scope reference validation is temporarily unavailable.",
        ),
        (ValueError, "Scope is unavailable", 400, "Scope is unavailable"),
    ],
)
async def test_managed_wiki_guard_errors_have_safe_http_responses(
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    error_type: type[Exception],
    diagnostic: str,
    expected_status: int,
    detail: str,
) -> None:
    monkeypatch.setattr(
        wiki,
        "_managed_admin_path",
        AsyncMock(return_value=(ScopeRef(provider="external", scope_type="account", scope_id="athens"),)),
    )
    page = AsyncMock(return_value=_page(), side_effect=error_type(diagnostic) if stage == "page" else None)
    monkeypatch.setattr(wiki, "upsert_managed_wiki_page", page)
    bindings = SimpleNamespace(
        list_bindings=AsyncMock(return_value=[]),
        upsert_binding=AsyncMock(side_effect=error_type(diagnostic) if stage == "binding" else None),
    )
    app = FastAPI()
    app.include_router(wiki.router, prefix="/api/v1")
    app.dependency_overrides[wiki._require_scope_admin] = lambda: SimpleNamespace(user_id="admin-1")
    app.dependency_overrides[wiki.get_scoped_resource_binding_service] = lambda: bindings
    request = wiki.ManagedWikiPageWriteRequest(
        target=_target(),
        page_path="operations/playbook.md",
        content="# Playbook",
        status="published",
    )
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://wiki.test"
    ) as client:
        response = await client.put("/api/v1/wiki/managed/page", json=request.model_dump(mode="json"))
    assert response.status_code == expected_status
    assert response.json() == {"detail": detail}
    page.assert_awaited_once()
    if stage == "page":
        bindings.list_bindings.assert_not_awaited()
        bindings.upsert_binding.assert_not_awaited()
    else:
        bindings.upsert_binding.assert_awaited_once()
