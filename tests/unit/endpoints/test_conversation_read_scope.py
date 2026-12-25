"""Selected conversation reads use authoritative hierarchy and tenant boundaries."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException, Request
import pytest

from agentflow_core.app.endpoints import conversation_read_scope as reads, scope_selection
from agentflow_core.database.connection import set_current_tenant
from agentflow_core.identity.scope_partition import canonical_scope_partition
from agentflow_core.plugins.contracts import ScopeDirectoryError, ScopeOption, ScopePath, ScopeRef
from tests.fixtures.principals import authenticated_principal_fixture


def _option(kind, id, parent=None):
    return ScopeOption(
        ref=ScopeRef(provider="directory", scope_type=kind, scope_id=id),
        display_name=id,
        parent_ref=parent.ref if parent else None,
        metadata={"root": "network-a"},
    )


ROOT = _option("network", "network-a")
REGION = _option("region", "region-a", ROOT)
PLANT = _option("plant", "plant-a", REGION)


def _key(*options):
    return canonical_scope_partition("tenant-a", reads.scope_path_payload(ScopePath(segments=options)))


def _request(kind="region", id="region-a", headers=None):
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


class RegionProvider(reads.ConversationScopePolicy, scope_selection.PersonalScopePolicy):
    def conversation_read_scope(self, *, path):
        return {"network": "tenant", "region": frozenset({"plant"}), "plant": "exact"}[path.leaf.scope_type]

    def authorize_personal_scope(self, *, principal, scope, is_tenant_admin):
        if not is_tenant_admin:
            raise PermissionError
        self.require_personal_scope_partition(scope=scope)

    def require_personal_scope_partition(self, *, scope):
        if scope.scope_type != "plant":
            raise PermissionError


class InstalledProvider:
    def conversation_read_scope(self, *, path):
        return frozenset({"team"}) if path.leaf.scope_type == "division" else "exact"

    def authorize_personal_scope(self, *, principal, scope, is_tenant_admin):
        if not is_tenant_admin:
            raise PermissionError

    def require_personal_scope_partition(self, *, scope):
        return None


class UpdatedProvider(InstalledProvider, reads.ConversationScopePolicy, scope_selection.PersonalScopePolicy):
    def conversation_read_scope(self, *, path):
        return "tenant" if path.leaf.scope_type == "product" else super().conversation_read_scope(path=path)


@pytest.fixture
def context(monkeypatch):
    principal = authenticated_principal_fixture(
        user_id="conversation-admin", tenant_name="tenant-a", token_scopes=["agentflow:admin"]
    )
    set_current_tenant("tenant-a")
    resolver = RegionProvider()
    resolver.resolve_scope_path = AsyncMock(return_value=ScopePath(segments=(ROOT, REGION)))
    directory = SimpleNamespace(list_scope_options=AsyncMock(return_value=[PLANT]))
    monkeypatch.setattr(reads.settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "directory")
    monkeypatch.setattr(reads.settings, "AGENTFLOW_SCOPE_DIRECTORY_PROVIDER", "directory")
    monkeypatch.setattr(reads.settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "default")
    monkeypatch.setattr(reads.plugin_registry, "get_scope_resolver", lambda _: resolver)
    monkeypatch.setattr(reads.plugin_registry, "get_scope_directory_provider", lambda _: directory)
    return principal, resolver, directory


@pytest.mark.parametrize("size", [0, 1, 25])
async def test_region_and_child_plants_are_resolved_without_per_plant_calls(context, size):
    principal, resolver, directory = context
    children = [_option("plant", f"plant-{index}", REGION) for index in range(size)]
    directory.list_scope_options.return_value = children
    visibility = await reads.resolve_conversation_read_visibility(_request(), principal)
    expected_keys = [_key(ROOT, REGION), *(_key(ROOT, REGION, child) for child in children)]
    assert visibility.scope_partition_keys == tuple(sorted(expected_keys))
    assert visibility.tenant_name == "tenant-a"
    resolver.resolve_scope_path.assert_awaited_once()
    directory.list_scope_options.assert_awaited_once()
    assert directory.list_scope_options.await_args.kwargs["parent"] == REGION.ref
    assert directory.list_scope_options.await_args.kwargs["principal"].metadata["root"] == "network-a"


@pytest.mark.parametrize("path", [(ROOT, REGION, PLANT), (ROOT,)])
async def test_plant_and_tenant_reads_preserve_their_exact_boundaries(context, path):
    principal, resolver, directory = context
    resolver.resolve_scope_path.return_value = ScopePath(segments=path)
    leaf = path[-1].ref
    visibility = await reads.resolve_conversation_read_visibility(_request(leaf.scope_type, leaf.scope_id), principal)
    assert visibility.scope_partition_keys == ((_key(*path),) if leaf == PLANT.ref else None)
    directory.list_scope_options.assert_not_awaited()


@pytest.mark.parametrize("failure", ["partial", "padded", "unmapped", "wrong-leaf", "wrong-tenant", "sealed"])
async def test_invalid_selected_scope_never_becomes_unrestricted(context, failure, monkeypatch):
    principal, resolver, directory = context
    request = _request()
    if failure == "partial":
        request = _request(headers={"x-agentflow-scope-id": "region-a"})
    elif failure == "padded":
        request = _request(id=" region-a")
    elif failure == "unmapped":
        monkeypatch.setattr(scope_selection, "require_scope_tenant_mapping", AsyncMock(side_effect=HTTPException(403)))
    elif failure == "wrong-leaf":
        resolver.resolve_scope_path.return_value = ScopePath(segments=(ROOT, REGION, PLANT))
    elif failure == "wrong-tenant":
        set_current_tenant("tenant-b")
    elif failure == "sealed":
        principal = principal.model_copy(update={"token_use": "runtime_session"})
    with pytest.raises(HTTPException) as error:
        await reads.resolve_conversation_read_visibility(request, principal)
    assert error.value.status_code == 403
    directory.list_scope_options.assert_not_awaited()


@pytest.mark.parametrize("failure", ["unavailable", "sibling", "disabled"])
async def test_bad_region_directory_fails_closed(context, failure):
    principal, _, directory = context
    if failure == "unavailable":
        directory.list_scope_options.side_effect = ScopeDirectoryError("offline")
    else:
        child = (
            PLANT.model_copy(update={"disabled": True})
            if failure == "disabled"
            else _option("plant", "sibling", _option("region", "region-b", ROOT))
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


@pytest.mark.parametrize("provider", [InstalledProvider, UpdatedProvider, SimpleNamespace])
async def test_root_compatibility_and_explicit_adoption(context, provider, monkeypatch):
    principal, _, directory = context
    resolver = provider()
    monkeypatch.setattr(reads.plugin_registry, "get_scope_resolver", lambda _: resolver)
    for kind in ("product", "tenant") if provider is SimpleNamespace else ("product",):
        root = _option(kind, "root")
        resolver.resolve_scope_path = AsyncMock(return_value=ScopePath(segments=(root,)))
        assert (
            await reads.resolve_conversation_read_visibility(_request(kind, "root"), principal)
        ).scope_partition_keys is None
    division = _option("division", "d", root)
    team = _option("team", "t", division)
    directory.list_scope_options.return_value = [team]
    for path in ((root, division), (root, division, team)):
        resolver.resolve_scope_path.return_value = ScopePath(segments=path)
        request = _request(path[-1].ref.scope_type, path[-1].ref.scope_id)
        if provider is UpdatedProvider:
            visibility = await reads.resolve_conversation_read_visibility(request, principal)
            assert set(visibility.scope_partition_keys) == {_key(*path), _key(root, division, team)}
        else:
            with pytest.raises(HTTPException) as error:
                await reads.resolve_conversation_read_visibility(request, principal)
            assert error.value.status_code == 403


@pytest.mark.parametrize(
    "answer",
    [
        PermissionError(),
        RuntimeError(),
        None,
        False,
        "other",
        frozenset(),
        frozenset({"plant", " "}),
        frozenset({"plant", 1}),
    ],
)
async def test_no_tenant_fallback_after_adoption(context, answer):
    principal, resolver, directory = context
    directory.list_scope_options.return_value = []
    resolver.resolve_scope_path.return_value = ScopePath(segments=(_option("product", "p"),))
    resolver.conversation_read_scope = Mock(side_effect=[answer])
    with pytest.raises(HTTPException) as error:
        await reads.resolve_conversation_read_visibility(_request("product", "p"), principal)
    assert error.value.status_code == (503 if isinstance(answer, RuntimeError) else 403)


@pytest.mark.parametrize(
    "failure", ["parent", "disabled", "nested-tenant", "invalid-directory", "provider", "type", "tenant"]
)
async def test_invalid_expansion(context, monkeypatch, failure):
    principal, resolver, directory = context
    if failure in {"parent", "disabled"}:
        changes = {"parent_ref": None} if failure == "parent" else {"disabled": True}
        resolver.resolve_scope_path.return_value = ScopePath(segments=(ROOT, REGION.model_copy(update=changes)))
    elif failure == "nested-tenant":
        resolver.conversation_read_scope = lambda **_: "tenant"
    elif failure == "invalid-directory":
        directory.list_scope_options.return_value = {}
    elif failure == "provider":
        directory.list_scope_options.return_value = [
            PLANT.model_copy(update={"ref": PLANT.ref.model_copy(update={"provider": "foreign"})})
        ]
    elif failure == "type":
        directory.list_scope_options.return_value = [_option("region", "sibling", REGION)]
    else:
        monkeypatch.setattr(reads.settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "directory")
        mapper = SimpleNamespace(resolve_tenant_mapping=AsyncMock(return_value=SimpleNamespace(tenant_name="foreign")))
        monkeypatch.setattr(reads.plugin_registry, "get_tenant_mapping_provider", lambda _: mapper)
    with pytest.raises(HTTPException) as error:
        await reads.resolve_conversation_read_visibility(_request(), principal)
    assert error.value.status_code == 403


@pytest.mark.parametrize(
    "provider,kind,allowed",
    [
        (RegionProvider, "plant", True),
        (UpdatedProvider, "team", True),
        (InstalledProvider, "team", False),
        (SimpleNamespace, "account", True),
        (SimpleNamespace, "hq", True),
        (SimpleNamespace, "product", False),
        (SimpleNamespace, "tenant", False),
    ],
)
async def test_personal_scope_selection_and_partition(context, monkeypatch, provider, kind, allowed):
    from agentflow_core.execution import runtime_partition as runtime

    principal, _, _ = context
    resolver = provider()
    leaf = _option(kind, "leaf", ROOT)
    resolver.resolve_scope_path = AsyncMock(return_value=ScopePath(segments=(ROOT, leaf)))
    monkeypatch.setattr(reads.plugin_registry, "get_scope_resolver", lambda _: resolver)
    monkeypatch.setattr(reads.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
    if allowed:
        selected = await scope_selection.resolve_scoped_personal_principal(_request(kind, "leaf"), principal)
        monkeypatch.setattr(runtime, "get_auth_principal", lambda: selected)
        assert runtime.current_personal_scope_partition() == _key(ROOT, leaf)
    else:
        with pytest.raises(HTTPException) as error:
            await scope_selection.resolve_scoped_personal_principal(_request(kind, "leaf"), principal)
        assert error.value.status_code == 403
        selected = scope_selection.principal_with_verified_scope(
            principal, provider_id="directory", scope_path=resolver.resolve_scope_path.return_value
        )
        monkeypatch.setattr(runtime, "get_auth_principal", lambda: selected)
        with pytest.raises(runtime.PersonalScopePartitionRequired):
            runtime.current_personal_scope_partition()


@pytest.mark.parametrize("answer", [False, True, PermissionError(), RuntimeError()])
async def test_personal_policy_must_succeed_even_at_legacy_level(context, monkeypatch, answer):
    from agentflow_core.execution import runtime_partition as runtime

    principal, resolver, _ = context
    path = ScopePath(segments=(_option("account", "a"),))
    resolver.resolve_scope_path.return_value = path
    resolver.authorize_personal_scope = Mock(side_effect=[answer])
    with pytest.raises(HTTPException) as error:
        await scope_selection.resolve_scoped_personal_principal(_request("account", "a"), principal)
    assert error.value.status_code == (503 if isinstance(answer, RuntimeError) else 403)
    selected = scope_selection.principal_with_verified_scope(principal, provider_id="directory", scope_path=path)
    monkeypatch.setattr(runtime, "get_auth_principal", lambda: selected)
    monkeypatch.setattr(reads.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
    resolver.require_personal_scope_partition = Mock(side_effect=[answer])
    with pytest.raises(runtime.PersonalScopePartitionRequired):
        runtime.current_personal_scope_partition()
