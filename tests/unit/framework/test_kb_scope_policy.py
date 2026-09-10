from __future__ import annotations

import pytest

from framework.knowledge.scope_policy import (
    KnowledgeBaseOwnerError,
    KnowledgeBaseScopeAuthority,
    KnowledgeBaseScopeProjection,
    owner_scope_from_columns,
    scope_refs_from_runtime_path,
)
from framework.plugins.contracts import ScopeRef

pytestmark = [pytest.mark.unit, pytest.mark.fast]

PRODUCT = ScopeRef(provider="xplor", scope_type="product", scope_id="product-1")
NATIONAL_HQ = ScopeRef(provider="xplor", scope_type="hq", scope_id="national-hq")
DOWNTOWN = ScopeRef(provider="xplor", scope_type="account", scope_id="downtown")
AIRPORT = ScopeRef(provider="xplor", scope_type="account", scope_id="airport")
FRANCHISE_HQ = ScopeRef(provider="xplor", scope_type="hq", scope_id="franchise-hq")


@pytest.mark.parametrize(
    ("owner", "relation", "can_read", "can_manage"),
    [
        (PRODUCT, "inherited", True, False),
        (NATIONAL_HQ, "inherited", True, False),
        (DOWNTOWN, "local", True, True),
        (AIRPORT, "out_of_scope", False, False),
        (FRANCHISE_HQ, "out_of_scope", False, False),
        (None, "unknown", False, False),
    ],
)
def test_account_owner_relations_fail_closed(
    owner: ScopeRef | None,
    relation: str,
    can_read: bool,
    can_manage: bool,
) -> None:
    authority = KnowledgeBaseScopeAuthority((PRODUCT, NATIONAL_HQ, DOWNTOWN))

    assert authority.relation(owner) == relation
    assert authority.can_read_owner(owner) is can_read
    assert authority.can_manage_owner(owner) is can_manage


def test_product_and_hq_manage_only_their_exact_owner_scope() -> None:
    product = KnowledgeBaseScopeAuthority((PRODUCT,))
    hq = KnowledgeBaseScopeAuthority((PRODUCT, NATIONAL_HQ))

    assert product.owner_fields(PRODUCT)["can_manage"] is True
    assert product.can_read_owner(NATIONAL_HQ) is False
    assert hq.owner_fields(NATIONAL_HQ)["can_manage"] is True
    assert hq.owner_fields(PRODUCT)["scope_relation"] == "inherited"
    assert hq.owner_fields(PRODUCT)["can_manage"] is False


def test_inventory_can_report_unknowns_without_granting_management() -> None:
    authority = KnowledgeBaseScopeAuthority(inventory=True)

    assert authority.can_read_owner(None)
    assert authority.can_read_owner(AIRPORT)
    assert not authority.can_manage_owner(None)
    assert not authority.can_manage_owner(AIRPORT)


def test_execution_projection_round_trips_and_separates_owner_from_binding_narrowing() -> None:
    projection = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority((PRODUCT, NATIONAL_HQ, DOWNTOWN)),
        effective_kb_ids=frozenset({"hq-kb", "local-kb"}),
        bound_kb_ids=frozenset({"hq-kb", "hidden-hq-kb"}),
    )

    restored = KnowledgeBaseScopeProjection.from_payload(projection.to_payload())

    assert restored == projection
    assert restored.allows(kb_id="local-kb", owner_scope=DOWNTOWN, manage=True)
    assert restored.allows(kb_id="hq-kb", owner_scope=NATIONAL_HQ, manage=False)
    assert not restored.allows(kb_id="hidden-hq-kb", owner_scope=NATIONAL_HQ, manage=False)
    assert not restored.allows(kb_id="sibling-kb", owner_scope=AIRPORT, manage=False)
    assert not restored.allows(kb_id="ownerless-kb", owner_scope=None, manage=False)


def test_owner_columns_are_all_or_none_and_trimmed() -> None:
    assert owner_scope_from_columns(None, None, None) is None
    assert owner_scope_from_columns("xplor", "account", "downtown") == DOWNTOWN
    with pytest.raises(KnowledgeBaseOwnerError, match="incomplete"):
        owner_scope_from_columns("xplor", None, "downtown")
    with pytest.raises(KnowledgeBaseOwnerError, match="invalid"):
        owner_scope_from_columns("xplor", "account", " ")


def test_signed_runtime_path_parser_denies_invalid_paths() -> None:
    assert scope_refs_from_runtime_path(
        [
            {"provider": "xplor", "scopeType": "product", "scopeId": "product-1"},
            {"provider": "xplor", "scopeType": "hq", "scopeId": "national-hq"},
            {"provider": "xplor", "scopeType": "account", "scopeId": "downtown"},
        ]
    ) == (PRODUCT, NATIONAL_HQ, DOWNTOWN)
    assert scope_refs_from_runtime_path([{"provider": "xplor", "scopeType": "account"}]) == ()
    assert scope_refs_from_runtime_path([{"provider": "xplor", "scope_type": "account", "scope_id": "downtown"}]) == ()
    assert scope_refs_from_runtime_path([{"provider": "xplor", "scopeType": "account", "scopeId": 7}]) == ()
    assert scope_refs_from_runtime_path(None) == ()
    assert scope_refs_from_runtime_path("not-a-path") == ()
    assert (
        scope_refs_from_runtime_path(
            [{"provider": "xplor", "scopeType": "account", "scopeId": "downtown", "unexpected": True}]
        )
        == ()
    )
    assert (
        scope_refs_from_runtime_path(
            [
                {"provider": "xplor", "scopeType": "product", "scopeId": "product-1"},
                {"provider": "other", "scopeType": "account", "scopeId": "downtown"},
            ]
        )
        == ()
    )
    assert (
        scope_refs_from_runtime_path(
            [
                {"provider": "xplor", "scopeType": "account", "scopeId": "downtown"},
                {"provider": "xplor", "scopeType": "account", "scopeId": "downtown"},
            ]
        )
        == ()
    )
