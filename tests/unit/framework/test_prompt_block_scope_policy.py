from types import SimpleNamespace

import pytest

from framework.prompts.scope_policy import can_manage_prompt_block, can_read_prompt_block

pytestmark = pytest.mark.unit


def principal(*segments):
    return SimpleNamespace(
        runtime_scope_path=tuple(
            {"provider": "test", "scopeType": kind, "scopeId": identity} for kind, identity in segments
        )
    )


def test_block_visibility_follows_verified_ancestry_and_management_requires_owner():
    hq_block = {"owner_scope": {"provider": "test", "scope_type": "hq", "scope_id": "hq-a"}}
    account_block = {"owner_scope": {"provider": "test", "scope_type": "account", "scope_id": "account-a"}}
    hq = principal(("tenant", "tenant"), ("hq", "hq-a"))
    account = principal(("tenant", "tenant"), ("hq", "hq-a"), ("account", "account-a"))
    sibling = principal(("tenant", "tenant"), ("hq", "hq-b"), ("account", "account-b"))
    assert can_read_prompt_block(hq_block, hq)
    assert can_read_prompt_block(hq_block, account)
    assert can_manage_prompt_block(hq_block, hq)
    assert not can_manage_prompt_block(hq_block, account)
    assert not can_read_prompt_block(hq_block, sibling)
    assert not can_read_prompt_block(hq_block, None)
    assert can_read_prompt_block(account_block, account)
    assert not can_read_prompt_block(account_block, hq)
    assert can_read_prompt_block({"owner_scope": None}, account)
    assert not can_manage_prompt_block({"owner_scope": None}, account)
    assert can_manage_prompt_block({"owner_scope": None}, principal(("tenant", "tenant")))


def test_malformed_scope_never_grants_access():
    block = {"owner_scope": {"provider": "test", "scope_type": "hq"}}
    assert not can_read_prompt_block(block, principal(("hq", "hq-a")))
    assert not can_manage_prompt_block(block, principal(("hq", "hq-a")))
