from types import SimpleNamespace

import pytest

from agentflow_core import catalog_scope_policy
from agentflow_core.catalog_scope_policy import can_manage_catalog_owner, can_read_catalog_owner
from agentflow_core.context.tool_context import current_auth_principal
from agentflow_core.plugins.catalog_scope import scope_refs_from_runtime_path
from agentflow_core.prompts.block_selection import filter_db_prompt_blocks_for_agent
from tests.fixtures.prompt_blocks import prompt_block_row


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


_HQ = {"provider": "test", "scope_type": "hq", "scope_id": "hq-a"}
_OWNERS = {
    "tenant_wide": None,
    "hq": _HQ,
    "account": {"provider": "test", "scope_type": "account", "scope_id": "account-a"},
    "sibling": {"provider": "test", "scope_type": "hq", "scope_id": "hq-b"},
    "other_provider": {**_HQ, "provider": "other"},
    "malformed": {"provider": "test", "scope_type": "hq"},
}
_ACCOUNT_PATH = (("tenant", "tenant"), ("hq", "hq-a"), ("account", "account-a"))


def _with_provider(provider: str):
    caller = principal(*_ACCOUNT_PATH)
    caller.runtime_provider = provider
    return caller


def _with_invalid_path():
    caller = principal(*_ACCOUNT_PATH)
    caller.runtime_scope_path += ({"provider": "test", "scopeType": "unit"},)
    return caller


@pytest.mark.parametrize(
    ("caller", "readable"),
    [
        pytest.param(None, ["tenant_wide"], id="no-principal"),
        pytest.param(principal(), ["tenant_wide"], id="no-selection"),
        pytest.param(principal(*_ACCOUNT_PATH[:2]), ["tenant_wide", "hq"], id="hq"),
        pytest.param(principal(*_ACCOUNT_PATH), ["tenant_wide", "hq", "account"], id="account"),
        pytest.param(_with_invalid_path(), ["tenant_wide"], id="invalid-path"),
        pytest.param(_with_provider("other"), ["tenant_wide"], id="provider-mismatch"),
    ],
)
def test_block_selection_returns_only_rows_the_current_caller_may_read(caller, readable):
    """Fails if selecting preloaded rows widens or narrows any caller's catalog, or keeps an earlier caller's scope."""
    rows = [prompt_block_row(name, owner_scope=owner) for name, owner in _OWNERS.items()]
    for current, expected in ((principal(*_ACCOUNT_PATH), ["tenant_wide", "hq", "account"]), (caller, readable)):
        token = current_auth_principal.set(current)
        try:
            assert [row.name for row in filter_db_prompt_blocks_for_agent(rows, "Agent")] == expected
        finally:
            current_auth_principal.reset(token)


@pytest.mark.parametrize("row_count", [1, 50])
def test_block_selection_resolves_the_callers_scope_once(row_count, monkeypatch):
    """Fails if the scope path is parsed again for every row, which dominated the CPU of a chat turn."""
    parses = []

    def parse(path):
        parses.append(path)
        return scope_refs_from_runtime_path(path)

    monkeypatch.setattr(catalog_scope_policy, "scope_refs_from_runtime_path", parse)
    rows = [prompt_block_row(f"block_{index}", owner_scope=_HQ) for index in range(row_count)]
    token = current_auth_principal.set(principal(*_ACCOUNT_PATH))
    try:
        assert len(filter_db_prompt_blocks_for_agent(rows, "Agent")) == row_count
    finally:
        current_auth_principal.reset(token)
    assert len(parses) == 1
