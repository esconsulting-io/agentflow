from types import SimpleNamespace

import pytest

from app.endpoints.knowledge_bases.helpers import can_read_knowledge_base, knowledge_base_access_predicate
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.unit


def _principal(
    *,
    user_id: str = canonical_test_user_id("auth0|reader"),
    principal_type: str = "user",
    scopes: list[str] | None = None,
) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=user_id,
        email="reader@example.com",
        tenant_name="contoso",
        principal_type=principal_type,  # type: ignore[arg-type]
        token_scopes=scopes or [],
    )


async def test_machine_principal_is_not_tenant_admin_for_kb_read_policy():
    private_kb = SimpleNamespace(is_public=False, created_by_user_id=canonical_test_user_id("auth0|owner"))

    assert (
        await can_read_knowledge_base(
            private_kb,
            _principal(user_id=canonical_test_user_id("auth0|reader"), principal_type="machine"),
        )
        is False
    )


async def test_machine_principal_can_only_read_delegated_user_or_public_kbs():
    owner_private_kb = SimpleNamespace(is_public=False, created_by_user_id=canonical_test_user_id("auth0|owner"))
    public_kb = SimpleNamespace(is_public=True, created_by_user_id=canonical_test_user_id("auth0|someone-else"))
    principal = _principal(user_id=canonical_test_user_id("auth0|owner"), principal_type="machine")

    assert await can_read_knowledge_base(owner_private_kb, principal) is True
    assert await can_read_knowledge_base(public_kb, principal) is True


async def test_machine_principal_catalog_predicate_is_owner_or_public_not_admin():
    predicate, params = await knowledge_base_access_predicate(
        _principal(user_id=canonical_test_user_id("auth0|delegated"), principal_type="machine"),
        table_alias="kb",
    )

    assert predicate == " AND (kb.is_public = true OR kb.created_by_user_id = :user_id)"
    assert params == {"user_id": canonical_test_user_id("auth0|delegated")}


async def test_admin_principal_catalog_predicate_is_unfiltered():
    predicate, params = await knowledge_base_access_predicate(
        _principal(user_id=canonical_test_user_id("auth0|admin"), scopes=["agentflow:admin"]),
        table_alias="kb",
    )

    assert predicate == ""
    assert params == {}
