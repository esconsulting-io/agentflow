from types import SimpleNamespace

import pytest

from framework.services.catalog_scope_policy import can_manage_catalog_owner, can_read_catalog_owner

pytestmark = pytest.mark.unit


def principal(*segments):
    return SimpleNamespace(
        runtime_provider="test",
        runtime_scope_path=tuple(
            {"provider": "test", "scopeType": kind, "scopeId": identity} for kind, identity in segments
        ),
    )


def test_block_visibility_follows_verified_ancestry_and_management_requires_owner():
    hq_owner = {"provider": "test", "scope_type": "hq", "scope_id": "hq-a"}
    account_owner = {"provider": "test", "scope_type": "account", "scope_id": "account-a"}
    hq = principal(("tenant", "tenant"), ("hq", "hq-a"))
    account = principal(("tenant", "tenant"), ("hq", "hq-a"), ("account", "account-a"))
    sibling = principal(("tenant", "tenant"), ("hq", "hq-b"), ("account", "account-b"))
    assert can_read_catalog_owner(hq_owner, hq)
    assert can_read_catalog_owner(hq_owner, account)
    assert can_manage_catalog_owner(hq_owner, hq)
    assert not can_manage_catalog_owner(hq_owner, account)
    assert not can_read_catalog_owner(hq_owner, sibling)
    assert not can_read_catalog_owner(hq_owner, None)
    assert can_read_catalog_owner(account_owner, account)
    assert not can_read_catalog_owner(account_owner, hq)
    assert can_read_catalog_owner(None, account)
    assert not can_manage_catalog_owner(None, account)
    assert can_manage_catalog_owner(None, principal(("tenant", "tenant")))


def test_malformed_scope_never_grants_access():
    owner = {"provider": "test", "scope_type": "hq"}
    assert not can_read_catalog_owner(owner, principal(("hq", "hq-a")))
    assert not can_manage_catalog_owner(owner, principal(("hq", "hq-a")))
