from __future__ import annotations

from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock
import uuid

from fastapi import HTTPException
import pytest

from app.endpoints import brand_profile, principal_guards, tenant_settings
from app.endpoints.principal_guards import AGENT_IDENTITY_WRITE_SCOPE, BRANDING_WRITE_SCOPE
from framework.database.connection import get_current_tenant, tenant_context
from framework.identity.principal import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _principal(
    *,
    scopes: tuple[str, ...],
    principal_type: Literal["user", "machine"] = "user",
    tenant_name: str = "tenant_alpha",
) -> AuthenticatedPrincipal:
    subject = "svc|tenant-settings" if principal_type == "machine" else "auth0|tenant-settings"
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id(subject),
        principal_type=principal_type,
        tenant_name=tenant_name,
        token_scopes=scopes,
    )


async def _invoke_branding_mutation(
    case: str,
    *,
    principal,
    mutation: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
):
    if case == "profile-update":
        monkeypatch.setattr(brand_profile, "update_brand_profile", mutation)
        return await brand_profile.put_brand_profile_endpoint(
            brand_profile.BrandProfileBase(company_name="Acme"),
            current_user=principal,
        )
    if case == "profile-regenerate":
        monkeypatch.setattr(brand_profile, "regenerate_brand_profile_from_website", mutation)
        return await brand_profile.regenerate_brand_profile_endpoint(current_user=principal)
    if case == "profile-reset":
        monkeypatch.setattr(brand_profile, "reset_brand_profile", mutation)
        return await brand_profile.reset_brand_profile_endpoint(current_user=principal)
    if case == "brand-assets":
        monkeypatch.setattr(tenant_settings, "update_brand_assets", mutation)
        return await tenant_settings.put_tenant_brand_assets(
            tenant_settings.TenantBrandAssets(logo_url="https://example.com/logo.png"),
            current_user=principal,
        )
    raise AssertionError(f"Unknown branding mutation case: {case}")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["profile-update", "profile-regenerate", "profile-reset", "brand-assets"],
)
async def test_branding_mutations_allow_narrow_scoped_non_admin(
    case: str,
    monkeypatch: pytest.MonkeyPatch,
):
    result = (
        {
            "website_url": None,
            "favicon_url": None,
            "logo_url": "https://example.com/logo.png",
            "icon_url": None,
        }
        if case == "brand-assets"
        else {"company_name": "Acme"}
    )
    mutation = AsyncMock(return_value=result)
    admin_lookup = AsyncMock(side_effect=AssertionError("narrow scope must not invoke tenant-admin lookup"))
    monkeypatch.setattr(principal_guards, "get_user_permission_type", admin_lookup)

    await _invoke_branding_mutation(
        case,
        principal=_principal(scopes=(BRANDING_WRITE_SCOPE,)),
        mutation=mutation,
        monkeypatch=monkeypatch,
    )

    mutation.assert_awaited_once()
    admin_lookup.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["profile-update", "profile-regenerate", "profile-reset", "brand-assets"],
)
async def test_branding_mutations_reject_ordinary_non_admin_before_mutation(
    case: str,
    monkeypatch: pytest.MonkeyPatch,
):
    mutation = AsyncMock()
    monkeypatch.setattr(
        principal_guards,
        "get_user_permission_type",
        AsyncMock(return_value="default"),
    )

    with pytest.raises(HTTPException) as exc_info:
        await _invoke_branding_mutation(
            case,
            principal=_principal(scopes=("agentflow:conversations",)),
            mutation=mutation,
            monkeypatch=monkeypatch,
        )

    assert exc_info.value.status_code == 403
    mutation.assert_not_awaited()


@pytest.mark.asyncio
async def test_branding_scope_preserves_request_tenant_context(monkeypatch: pytest.MonkeyPatch):
    seen_tenants: list[str | None] = []
    previous_tenant = get_current_tenant()

    async def capture_tenant(_fields: dict, *, updated_by: str) -> dict:
        assert updated_by
        seen_tenants.append(get_current_tenant())
        return {"company_name": "Acme"}

    monkeypatch.setattr(brand_profile, "update_brand_profile", capture_tenant)

    for tenant_name in ("tenant_alpha", "tenant_beta"):
        async with tenant_context(tenant_name):
            await brand_profile.put_brand_profile_endpoint(
                brand_profile.BrandProfileBase(company_name="Acme"),
                current_user=_principal(scopes=(BRANDING_WRITE_SCOPE,), tenant_name=tenant_name),
            )

    assert seen_tenants == ["tenant_alpha", "tenant_beta"]
    assert get_current_tenant() == previous_tenant


@pytest.mark.asyncio
async def test_agent_identity_mutation_allows_narrow_scoped_non_admin(monkeypatch: pytest.MonkeyPatch):
    agent_id = str(uuid.uuid4())
    list_active_agents = AsyncMock(return_value=[SimpleNamespace(id=agent_id, name="MainAgent", label="AI Agent")])
    mutation = AsyncMock(return_value={"MainAgent": "Acme Copilot"})
    monkeypatch.setattr(
        tenant_settings,
        "get_agent_registry",
        lambda: SimpleNamespace(list_active_agents=list_active_agents),
    )
    monkeypatch.setattr(tenant_settings, "set_agent_display_name_override", mutation)

    response = await tenant_settings.put_tenant_agent_display_name_setting(
        tenant_settings.TenantAgentDisplayNameUpdateRequest(display_name="Acme Copilot"),
        id=agent_id,
        current_user=_principal(scopes=(AGENT_IDENTITY_WRITE_SCOPE,)),
    )

    assert response.override_display_name == "Acme Copilot"
    mutation.assert_awaited_once_with(
        "MainAgent",
        "Acme Copilot",
        updated_by=canonical_test_user_id("auth0|tenant-settings"),
    )


@pytest.mark.asyncio
async def test_agent_identity_mutation_rejects_ordinary_non_admin_before_lookup(
    monkeypatch: pytest.MonkeyPatch,
):
    list_active_agents = AsyncMock()
    mutation = AsyncMock()
    monkeypatch.setattr(
        tenant_settings,
        "get_agent_registry",
        lambda: SimpleNamespace(list_active_agents=list_active_agents),
    )
    monkeypatch.setattr(tenant_settings, "set_agent_display_name_override", mutation)
    monkeypatch.setattr(
        principal_guards,
        "get_user_permission_type",
        AsyncMock(return_value="default"),
    )

    with pytest.raises(HTTPException) as exc_info:
        await tenant_settings.put_tenant_agent_display_name_setting(
            tenant_settings.TenantAgentDisplayNameUpdateRequest(display_name="Acme Copilot"),
            id=str(uuid.uuid4()),
            current_user=_principal(scopes=()),
        )

    assert exc_info.value.status_code == 403
    list_active_agents.assert_not_awaited()
    mutation.assert_not_awaited()
