"""Admin chat and settings requests share one verified personal partition."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from agentflow_core.context.tool_context import clear_context, set_auth_principal
from agentflow_core.execution import runtime_partition
from agentflow_core.execution.runtime_partition import (
    PersonalScopePartition,
    PersonalScopePartitionRequired,
    bound_scope_partition,
    current_personal_scope_partition,
    current_runtime_scope_partition,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.identity.scope_partition import canonical_scope_partition
from agentflow_core.memory import memory_service
from agentflow_core.utils.principal_ref import PrincipalRef
from agentflow_core.wiki import wiki_service

_PRODUCT = {"provider": "fabrikam", "scopeType": "product", "scopeId": "fabrikam-fitness"}
_HQ = {"provider": "fabrikam", "scopeType": "hq", "scopeId": "mt-fabrikam-studios-hq"}
_EAST_RIVER = (_PRODUCT, _HQ, {"provider": "fabrikam", "scopeType": "account", "scopeId": "mt-east-river-studio"})
_NORTH_LOOP = (_PRODUCT, _HQ, {"provider": "fabrikam", "scopeType": "account", "scopeId": "mt-north-loop-studio"})


def _admin(scope_path: tuple[dict[str, str], ...] = (), *, token_use: str | None = None) -> AuthenticatedPrincipal:
    """An admin bearer principal as ``principal_with_verified_scope`` leaves it for chat."""
    return AuthenticatedPrincipal(
        identity=PrincipalRef(provider="fabrikam-admin", issuer="https://issuer.test", subject="admin-1", kind="human"),
        tenant_name="fabrikam_fitness",
        token_use=token_use,
        runtime_provider="fabrikam" if scope_path else None,
        runtime_scope_path=scope_path,
    )


@pytest.fixture(autouse=True)
def _reset_context():
    clear_context()
    runtime_partition.clear_request_selected_scope_for_testing()
    yield
    clear_context()
    runtime_partition.clear_request_selected_scope_for_testing()


@pytest.fixture
def activated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime_partition.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
    monkeypatch.setattr(runtime_partition.plugin_registry, "get_scope_resolver", lambda _: object())


class _PersonalPolicy(runtime_partition.PersonalScopePolicy):
    def require_personal_scope_partition(self, *, scope):
        if scope.scope_type != "team":
            raise PermissionError("Personal resources require a team.")

    def authorize_personal_scope(self, *, principal, scope, is_tenant_admin):
        self.require_personal_scope_partition(scope=scope)


@pytest.mark.usefixtures("activated")
def test_policy_can_approve_teams_and_refuse_legacy_hq(monkeypatch):
    path = (_PRODUCT, _HQ)
    set_auth_principal(_admin(path))
    assert current_personal_scope_partition() == canonical_scope_partition("fabrikam_fitness", list(path))

    monkeypatch.setattr(runtime_partition.plugin_registry, "get_scope_resolver", lambda _: _PersonalPolicy())
    with pytest.raises(PersonalScopePartitionRequired):
        current_personal_scope_partition()
    team = (*path, {"provider": "fabrikam", "scopeType": "team", "scopeId": "team-a"})
    set_auth_principal(_admin(team))
    assert current_personal_scope_partition() == canonical_scope_partition("fabrikam_fitness", list(team))


@pytest.mark.usefixtures("activated")
def test_activated_admin_chat_uses_the_settings_partition_and_isolates_siblings() -> None:
    set_auth_principal(_admin(_EAST_RIVER))
    east_river = current_personal_scope_partition()

    assert east_river == canonical_scope_partition("fabrikam_fitness", list(_EAST_RIVER))
    assert current_runtime_scope_partition() == east_river

    set_auth_principal(_admin(_NORTH_LOOP))
    assert current_personal_scope_partition() == canonical_scope_partition("fabrikam_fitness", list(_NORTH_LOOP))
    assert current_personal_scope_partition() != east_river


def test_admin_chat_keeps_legacy_storage_while_activation_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime_partition.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", False)
    set_auth_principal(_admin(_EAST_RIVER))

    assert current_runtime_scope_partition() is None
    assert current_personal_scope_partition() is None


@pytest.mark.usefixtures("activated")
@pytest.mark.parametrize(
    "scope_path",
    [(), (_PRODUCT,)],
    ids=["no-selected-scope", "product-leaf"],
)
def test_activated_personal_access_without_verified_account_or_hq_fails_closed(
    scope_path: tuple[dict[str, str], ...],
) -> None:
    set_auth_principal(_admin(scope_path))

    with pytest.raises(PersonalScopePartitionRequired):
        current_personal_scope_partition()


@pytest.mark.usefixtures("activated")
def test_activated_personal_access_without_any_principal_fails_closed() -> None:
    with pytest.raises(PersonalScopePartitionRequired):
        current_personal_scope_partition()


@pytest.mark.usefixtures("activated")
def test_signed_runtime_session_ignores_selected_scope_resolution() -> None:
    partition = "scope:v1:sha256:" + "b" * 64
    principal = _admin(_EAST_RIVER, token_use="runtime_session").model_copy(
        update={"token_claims": {"scope_partition": partition, "scope_partition_enforced": True}}
    )
    set_auth_principal(principal)

    assert current_runtime_scope_partition() == partition
    assert current_personal_scope_partition() == partition


@pytest.mark.usefixtures("activated")
def test_background_binding_wins_and_restores_the_ambient_partition() -> None:
    set_auth_principal(_admin())
    scoped = canonical_scope_partition("fabrikam_fitness", list(_NORTH_LOOP))

    with bound_scope_partition(scoped):
        assert current_runtime_scope_partition() == scoped
        assert current_personal_scope_partition() == scoped
    # A legacy conversation binds the legacy namespace explicitly instead of failing closed.
    with bound_scope_partition(None):
        assert current_runtime_scope_partition() is None
        assert current_personal_scope_partition() is None

    assert current_runtime_scope_partition() is None
    with pytest.raises(PersonalScopePartitionRequired):
        current_personal_scope_partition()


@pytest.mark.parametrize("value", ["", " padded"])
def test_background_binding_rejects_inexact_partitions(value: str) -> None:
    with pytest.raises(ValueError), bound_scope_partition(value):
        pass


@pytest.mark.usefixtures("activated")
async def test_admin_chat_memory_and_wiki_writes_land_in_the_selected_partition() -> None:
    set_auth_principal(_admin(_EAST_RIVER))
    expected = canonical_scope_partition("fabrikam_fitness", list(_EAST_RIVER))
    memory_db = AsyncMock()
    wiki_store = AsyncMock()

    with (
        patch.object(memory_service, "get_memory_store", AsyncMock(return_value=memory_db)),
        patch.object(memory_service, "invalidate_user_prompt_block_cache"),
        patch.object(wiki_service, "get_database", AsyncMock()),
        patch.object(wiki_service, "WikiStore", return_value=wiki_store),
    ):
        await memory_service.list_core_memories("admin-1")
        await wiki_service.get_wiki_page("admin-1", "ops/notes.md", partition=PersonalScopePartition.current())

    assert memory_db.list_memories.await_args.kwargs["scope_partition_key"] == expected
    assert wiki_store.get_wiki_page.await_args.kwargs["scope_partition_key"] == expected


@pytest.mark.usefixtures("activated")
async def test_unscoped_activated_chat_memory_access_never_reaches_storage() -> None:
    set_auth_principal(_admin())
    memory_db = AsyncMock()

    with (
        patch.object(memory_service, "get_memory_store", AsyncMock(return_value=memory_db)),
        pytest.raises(PersonalScopePartitionRequired),
    ):
        await memory_service.list_core_memories("admin-1")

    memory_db.list_memories.assert_not_called()


@pytest.mark.usefixtures("activated")
def test_request_selected_scope_survives_reauthentication_but_not_other_principals() -> None:
    from agentflow_core.execution.runtime_partition import bind_request_selected_scope

    bind_request_selected_scope(_admin(_EAST_RIVER))
    expected = canonical_scope_partition("fabrikam_fitness", list(_EAST_RIVER))

    # Endpoint authentication rebinds the unscoped principal for the same caller.
    set_auth_principal(_admin())
    assert current_runtime_scope_partition() == expected
    assert current_personal_scope_partition() == expected

    from agentflow_core.context.tool_context import build_internal_proxy_principal
    from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot

    proxy = build_internal_proxy_principal(tenant_id="fabrikam_fitness", user_id=_admin().user_id)
    snapshot = RuntimeScopeSnapshot.capture(proxy)
    assert snapshot is not None
    assert snapshot.runtime_scope_path == tuple(_EAST_RIVER)

    other = _admin().model_copy(
        update={
            "identity": PrincipalRef(
                provider="fabrikam-admin", issuer="https://issuer.test", subject="admin-2", kind="human"
            )
        }
    )
    set_auth_principal(other)
    assert current_runtime_scope_partition() is None


def test_request_selected_scope_rejects_unverified_or_signed_principals() -> None:
    from agentflow_core.execution.runtime_partition import bind_request_selected_scope

    with pytest.raises(ValueError):
        bind_request_selected_scope(_admin())
    with pytest.raises(ValueError):
        bind_request_selected_scope(_admin(_EAST_RIVER, token_use="runtime_session"))
