from __future__ import annotations

from typing import Literal
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints import brand_profile, tenant_settings
from agentflow_core.app.endpoints.principal_guards import BRANDING_WRITE_SCOPE
from agentflow_core.database.connection import get_current_tenant, tenant_context
from agentflow_core.identity.principal import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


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


async def _apply_route_policies(endpoint, principal, router=brand_profile.router) -> None:
    """Run the registry policy gates FastAPI runs before ``endpoint`` (direct calls skip route dependencies)."""
    from fastapi.routing import APIRoute

    from agentflow_core.app.authorization import POLICY_MARKER

    route = next(r for r in router.routes if isinstance(r, APIRoute) and r.endpoint is endpoint)
    gates = [d.call for d in route.dependant.dependencies if getattr(d.call, POLICY_MARKER, None) is not None]
    assert gates, f"{endpoint.__name__} declares no registry policy"
    for gate in gates:
        await gate(principal)


async def _invoke_branding_mutation(
    case: str,
    *,
    principal,
    mutation: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
):
    if case == "profile-update":
        monkeypatch.setattr(brand_profile, "update_brand_profile", mutation)
        await _apply_route_policies(brand_profile.put_brand_profile_endpoint, principal)
        return await brand_profile.put_brand_profile_endpoint(
            brand_profile.BrandProfileBase(company_name="Acme"),
            current_user=principal,
        )
    if case == "profile-regenerate":
        monkeypatch.setattr(brand_profile, "regenerate_brand_profile_from_website", mutation)
        await _apply_route_policies(brand_profile.regenerate_brand_profile_endpoint, principal)
        return await brand_profile.regenerate_brand_profile_endpoint(current_user=principal)
    if case == "profile-reset":
        monkeypatch.setattr(brand_profile, "reset_brand_profile", mutation)
        await _apply_route_policies(brand_profile.reset_brand_profile_endpoint, principal)
        return await brand_profile.reset_brand_profile_endpoint(current_user=principal)
    if case == "brand-assets":
        monkeypatch.setattr(tenant_settings, "update_brand_assets", mutation)
        await _apply_route_policies(tenant_settings.put_tenant_brand_assets, principal, tenant_settings.router)
        return await tenant_settings.put_tenant_brand_assets(
            tenant_settings.TenantBrandAssets(logo_url="https://example.com/logo.png"),
            current_user=principal,
        )
    raise AssertionError(f"Unknown branding mutation case: {case}")


@pytest.mark.protected_behavior("security-0283")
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
    await _invoke_branding_mutation(
        case,
        principal=_principal(scopes=(BRANDING_WRITE_SCOPE,)),
        mutation=mutation,
        monkeypatch=monkeypatch,
    )

    mutation.assert_awaited_once()


@pytest.mark.protected_behavior("security-0284")
@pytest.mark.parametrize(
    "case",
    ["profile-update", "profile-regenerate", "profile-reset", "brand-assets"],
)
async def test_branding_mutations_reject_ordinary_non_admin_before_mutation(
    case: str,
    monkeypatch: pytest.MonkeyPatch,
):
    mutation = AsyncMock()
    with pytest.raises((HTTPException, ApiError)) as exc_info:
        await _invoke_branding_mutation(
            case,
            principal=_principal(scopes=("agentflow:conversations",)),
            mutation=mutation,
            monkeypatch=monkeypatch,
        )

    assert exc_info.value.status_code == 403
    mutation.assert_not_awaited()


@pytest.mark.protected_behavior("security-0285")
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
