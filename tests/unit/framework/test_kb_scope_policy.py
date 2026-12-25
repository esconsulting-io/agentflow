from __future__ import annotations

import pytest

from agentflow_core.knowledge.runtime_scope import runtime_principal_can_read_owner
from agentflow_core.plugins.catalog_scope import scope_refs_from_runtime_path
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.plugins.knowledge_scope import (
    KnowledgeBaseOwnerError,
    KnowledgeBaseScopeAuthority,
    KnowledgeBaseScopeProjection,
    owner_scope_from_columns,
)
from tests.utils.principal_fakes import principal_namespace

PRODUCT = ScopeRef(provider="fabrikam", scope_type="product", scope_id="product-1")
NATIONAL_HQ = ScopeRef(provider="fabrikam", scope_type="hq", scope_id="national-hq")
DOWNTOWN = ScopeRef(provider="fabrikam", scope_type="account", scope_id="downtown")
AIRPORT = ScopeRef(provider="fabrikam", scope_type="account", scope_id="airport")
FRANCHISE_HQ = ScopeRef(provider="fabrikam", scope_type="hq", scope_id="franchise-hq")


@pytest.mark.parametrize(
    ("owner", "relation", "can_read", "can_manage"),
    [
        (PRODUCT, "inherited", True, False),
        (NATIONAL_HQ, "inherited", True, False),
        (DOWNTOWN, "local", True, True),
        (AIRPORT, "out_of_scope", False, False),
        (FRANCHISE_HQ, "out_of_scope", False, False),
        (None, "tenant", True, False),
    ],
)
def test_account_owner_relations(
    owner: ScopeRef | None,
    relation: str,
    can_read: bool,
    can_manage: bool,
) -> None:
    authority = KnowledgeBaseScopeAuthority((PRODUCT, NATIONAL_HQ, DOWNTOWN))

    assert authority.relation(owner) == relation
    assert authority.can_read_owner(owner) is can_read
    assert authority.can_manage_owner(owner) is can_manage


def test_root_manages_tenant_wide_and_hq_manages_only_its_exact_owner_scope() -> None:
    unselected = KnowledgeBaseScopeAuthority()
    product = KnowledgeBaseScopeAuthority((PRODUCT,))
    hq = KnowledgeBaseScopeAuthority((PRODUCT, NATIONAL_HQ))

    assert unselected.can_manage_owner(None) is True
    assert unselected.can_read_owner(PRODUCT) is False
    assert product.can_manage_owner(None) is True
    assert product.can_read_owner(NATIONAL_HQ) is False
    assert hq.can_manage_owner(NATIONAL_HQ) is True
    assert hq.can_manage_owner(None) is False
    assert hq.relation(PRODUCT) == "inherited"
    assert hq.can_manage_owner(PRODUCT) is False


def test_inventory_reads_every_owner_without_granting_management() -> None:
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
    assert owner_scope_from_columns("fabrikam", "account", "downtown") == DOWNTOWN
    with pytest.raises(KnowledgeBaseOwnerError, match="incomplete"):
        owner_scope_from_columns("fabrikam", None, "downtown")
    with pytest.raises(KnowledgeBaseOwnerError, match="invalid"):
        owner_scope_from_columns("fabrikam", "account", " ")


@pytest.mark.parametrize("runtime", [False, True])
@pytest.mark.parametrize("effective", [None, frozenset(), frozenset({"allowed"})])
@pytest.mark.parametrize("bound", [None, frozenset()])
def test_saved_explicit_ids_remain_a_read_ceiling_without_exact_flag(runtime, effective, bound) -> None:
    projection = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority((DOWNTOWN,)),
        effective_kb_ids=effective,
        bound_kb_ids=bound,
        runtime=runtime,
    )
    restored = KnowledgeBaseScopeProjection.from_payload(projection.to_payload())

    assert restored.allows(kb_id="other", owner_scope=DOWNTOWN, manage=False) is (effective is None)
    assert restored.allows(kb_id="allowed", owner_scope=DOWNTOWN, manage=False) is (effective != frozenset())


def test_saved_execution_projection_rejects_operator_inventory_authority() -> None:
    payload = KnowledgeBaseScopeProjection(authority=KnowledgeBaseScopeAuthority((DOWNTOWN,))).to_payload()
    payload["inventory"] = True

    with pytest.raises(KnowledgeBaseOwnerError, match="inventory"):
        KnowledgeBaseScopeProjection.from_payload(payload)


def test_signed_runtime_path_parser_denies_invalid_paths() -> None:
    assert scope_refs_from_runtime_path(
        [
            {"provider": "fabrikam", "scopeType": "product", "scopeId": "product-1"},
            {"provider": "fabrikam", "scopeType": "hq", "scopeId": "national-hq"},
            {"provider": "fabrikam", "scopeType": "account", "scopeId": "downtown"},
        ]
    ) == (PRODUCT, NATIONAL_HQ, DOWNTOWN)
    assert scope_refs_from_runtime_path([{"provider": "fabrikam", "scopeType": "account"}]) == ()
    assert (
        scope_refs_from_runtime_path([{"provider": "fabrikam", "scope_type": "account", "scope_id": "downtown"}]) == ()
    )
    assert scope_refs_from_runtime_path([{"provider": "fabrikam", "scopeType": "account", "scopeId": 7}]) == ()
    assert scope_refs_from_runtime_path(None) == ()
    assert scope_refs_from_runtime_path("not-a-path") == ()
    assert (
        scope_refs_from_runtime_path(
            [{"provider": "fabrikam", "scopeType": "account", "scopeId": "downtown", "unexpected": True}]
        )
        == ()
    )
    assert (
        scope_refs_from_runtime_path(
            [
                {"provider": "fabrikam", "scopeType": "product", "scopeId": "product-1"},
                {"provider": "other", "scopeType": "account", "scopeId": "downtown"},
            ]
        )
        == ()
    )
    assert (
        scope_refs_from_runtime_path(
            [
                {"provider": "fabrikam", "scopeType": "account", "scopeId": "downtown"},
                {"provider": "fabrikam", "scopeType": "account", "scopeId": "downtown"},
            ]
        )
        == ()
    )


def test_runtime_owner_ceiling_without_a_signed_scope_reads_only_tenant_wide() -> None:
    principal = principal_namespace(runtime_provider=None, runtime_scope_path=())

    assert runtime_principal_can_read_owner(principal, None) is True
    assert runtime_principal_can_read_owner(principal, DOWNTOWN) is False


def test_runtime_owner_ceiling_allows_tenant_wide_ancestors_and_local_but_not_siblings() -> None:
    principal = principal_namespace(
        runtime_provider="fabrikam",
        runtime_scope_path=(
            {"provider": "fabrikam", "scopeType": "product", "scopeId": "product-1"},
            {"provider": "fabrikam", "scopeType": "hq", "scopeId": "national-hq"},
            {"provider": "fabrikam", "scopeType": "account", "scopeId": "downtown"},
        ),
    )

    assert runtime_principal_can_read_owner(principal, PRODUCT) is True
    assert runtime_principal_can_read_owner(principal, DOWNTOWN) is True
    assert runtime_principal_can_read_owner(principal, AIRPORT) is False
    assert runtime_principal_can_read_owner(principal, None) is True


def test_runtime_owner_ceiling_denies_a_malformed_nonempty_path() -> None:
    principal = principal_namespace(
        runtime_provider="fabrikam",
        runtime_scope_path=({"provider": "fabrikam", "scopeType": "account"},),
    )

    assert runtime_principal_can_read_owner(principal, DOWNTOWN) is False
    assert runtime_principal_can_read_owner(principal, None) is False


def test_loaded_kb_read_policy_checks_exact_saved_ids_within_the_owner_path() -> None:
    from agentflow_core.context.tool_context import clear_context, set_knowledge_base_scope
    from agentflow_core.knowledge.runtime_scope import runtime_principal_can_read_knowledge_base

    set_knowledge_base_scope(
        KnowledgeBaseScopeProjection(
            authority=KnowledgeBaseScopeAuthority((PRODUCT, NATIONAL_HQ, DOWNTOWN)),
            effective_kb_ids=frozenset({"local"}),
            exact_projection=True,
            runtime=True,
        )
    )
    try:
        assert runtime_principal_can_read_knowledge_base(None, "local", DOWNTOWN)
        assert not runtime_principal_can_read_knowledge_base(None, "not-granted", NATIONAL_HQ)
    finally:
        clear_context()
