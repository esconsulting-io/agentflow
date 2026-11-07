"""Selected conversation reads use authoritative hierarchy and tenant boundaries."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException, Request
import pytest

from app.endpoints import conversation_read_scope as reads, scope_selection
from framework.database.connection import set_current_tenant
from framework.plugins.contracts import ScopeDirectoryError, ScopeOption, ScopePath, ScopeRef
from framework.services.runtime_scope_policy_snapshot_service import canonical_scope_partition
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _option(kind, id, parent=None):
    return ScopeOption(
        ref=ScopeRef(provider="directory", scope_type=kind, scope_id=id),
        display_name=id,
        parent_ref=parent.ref if parent else None,
        metadata={"root": "product-a"},
    )


ROOT = _option("product", "product-a")
HQ = _option("hq", "hq-a", ROOT)
ACCOUNT = _option("account", "account-a", HQ)


def _key(*options):
    return canonical_scope_partition("tenant-a", reads.scope_path_payload(ScopePath(segments=options)))


def _request(kind="hq", id="hq-a", headers=None):
    selected = (
        headers
        if headers is not None
        else {
            "x-agentflow-scope-provider": "directory",
            "x-agentflow-scope-type": kind,
            "x-agentflow-scope-id": id,
        }
    )
    return Request({"type": "http", "headers": [(k.encode(), v.encode()) for k, v in selected.items()]})


@pytest.fixture
def context(monkeypatch):
    principal = authenticated_principal_fixture(
        user_id="conversation-admin", tenant_name="tenant-a", token_scopes=["agentflow:admin"]
    )
    set_current_tenant("tenant-a")
    resolver = SimpleNamespace(resolve_scope_path=AsyncMock(return_value=ScopePath(segments=(ROOT, HQ))))
    directory = SimpleNamespace(list_scope_options=AsyncMock(return_value=[ACCOUNT]))
    monkeypatch.setattr(reads.settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "directory")
    monkeypatch.setattr(reads.settings, "AGENTFLOW_SCOPE_DIRECTORY_PROVIDER", "directory")
    monkeypatch.setattr(reads.settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "default")
    monkeypatch.setattr(reads.plugin_registry, "get_scope_resolver", lambda _: resolver)
    monkeypatch.setattr(reads.plugin_registry, "get_scope_directory_provider", lambda _: directory)
    return principal, resolver, directory


@pytest.mark.parametrize("size", [0, 1, 25])
async def test_hq_and_child_accounts_are_resolved_once_without_per_account_calls(context, size):
    principal, resolver, directory = context
    children = [_option("account", f"account-{index}", HQ) for index in range(size)]
    directory.list_scope_options.return_value = children
    visibility = await reads.resolve_conversation_read_visibility(_request(), principal)
    expected_keys = [_key(ROOT, HQ), *(_key(ROOT, HQ, child) for child in children)]
    assert visibility.scope_partition_keys == tuple(sorted(expected_keys))
    assert visibility.tenant_name == "tenant-a"
    resolver.resolve_scope_path.assert_awaited_once()
    directory.list_scope_options.assert_awaited_once()
    assert directory.list_scope_options.await_args.kwargs["parent"] == HQ.ref
    assert directory.list_scope_options.await_args.kwargs["principal"].metadata["root"] == "product-a"


@pytest.mark.parametrize("path", [(ROOT, HQ, ACCOUNT), (ROOT,)])
async def test_account_and_tenant_reads_preserve_their_exact_boundaries(context, path):
    principal, resolver, directory = context
    resolver.resolve_scope_path.return_value = ScopePath(segments=path)
    leaf = path[-1].ref
    visibility = await reads.resolve_conversation_read_visibility(_request(leaf.scope_type, leaf.scope_id), principal)
    assert visibility.scope_partition_keys == ((_key(*path),) if leaf == ACCOUNT.ref else None)
    directory.list_scope_options.assert_not_awaited()


@pytest.mark.parametrize("failure", ["partial", "padded", "unmapped", "wrong-leaf", "wrong-tenant", "sealed"])
async def test_invalid_selected_scope_never_becomes_unrestricted(context, failure, monkeypatch):
    principal, resolver, directory = context
    request = _request()
    if failure == "partial":
        request = _request(headers={"x-agentflow-scope-id": "hq-a"})
    elif failure == "padded":
        request = _request(id=" hq-a")
    elif failure == "unmapped":
        monkeypatch.setattr(scope_selection, "require_scope_tenant_mapping", AsyncMock(side_effect=HTTPException(403)))
    elif failure == "wrong-leaf":
        resolver.resolve_scope_path.return_value = ScopePath(segments=(ROOT, HQ, ACCOUNT))
    elif failure == "wrong-tenant":
        set_current_tenant("tenant-b")
    elif failure == "sealed":
        principal = principal.model_copy(update={"token_use": "runtime_session"})
    with pytest.raises(HTTPException) as error:
        await reads.resolve_conversation_read_visibility(request, principal)
    assert error.value.status_code == 403
    directory.list_scope_options.assert_not_awaited()


@pytest.mark.parametrize("failure", ["unavailable", "sibling", "disabled"])
async def test_bad_hq_directory_fails_closed(context, failure):
    principal, _, directory = context
    if failure == "unavailable":
        directory.list_scope_options.side_effect = ScopeDirectoryError("offline")
    else:
        child = (
            ACCOUNT.model_copy(update={"disabled": True})
            if failure == "disabled"
            else _option("account", "sibling", _option("hq", "hq-b", ROOT))
        )
        directory.list_scope_options.return_value = [child]
    with pytest.raises(HTTPException) as error:
        await reads.resolve_conversation_read_visibility(_request(), principal)
    assert error.value.status_code == (503 if failure == "unavailable" else 403)


async def test_no_selection_keeps_existing_behavior(context):
    principal, resolver, directory = context
    assert await reads.resolve_conversation_read_visibility(_request(headers={}), principal) is None
    resolver.resolve_scope_path.assert_not_awaited()
    directory.list_scope_options.assert_not_awaited()


async def test_scope_resolution_directory_failure_is_reported_as_unavailable(context):
    principal, resolver, directory = context
    resolver.resolve_scope_path.side_effect = ScopeDirectoryError("offline")
    with pytest.raises(HTTPException) as error:
        await reads.resolve_conversation_read_visibility(_request(), principal)
    assert error.value.status_code == 503
    directory.list_scope_options.assert_not_awaited()
