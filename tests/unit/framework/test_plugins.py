from pydantic import ValidationError
import pytest

from framework.plugins import (
    AuthPrincipal,
    DuplicatePluginProviderError,
    ScopeDirectoryLoadingError,
    ScopeOption,
    ScopePath,
    ScopeRef,
)
from framework.plugins.registry import PluginProviderNotFoundError, PluginProviderSelection, PluginRegistry

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_default_providers_keep_tenant_only_behavior_available():
    registry = PluginRegistry()
    registry.validate_provider_selection(PluginProviderSelection())

    assert {kind: tuple(providers) for kind, providers in registry.snapshot().items()} == {
        "admin_auth": ("default",),
        "runtime_auth": ("default",),
        "scope_directory": ("default",),
        "scope_resolver": ("default",),
        "tenant_mapping": ("default",),
    }

    principal = AuthPrincipal(provider="agentflow", issuer="https://issuer.example", subject="auth0|user")
    scope = ScopeRef(provider="agentflow", scope_type="tenant", scope_id="tenant_a")

    assert await registry.get_admin_auth_provider("default").authenticate(token=None) is None
    assert await registry.get_runtime_auth_provider("default").authenticate(token="external-token") is None
    assert await registry.get_scope_directory_provider("default").list_scope_options(principal=principal) == ()
    assert await registry.get_scope_resolver("default").resolve_scope_path(principal=principal, scope=scope) is None
    assert await registry.get_tenant_mapping_provider("default").resolve_tenant_mapping(principal=principal) is None


def test_registry_rejects_duplicate_provider_ids():
    registry = PluginRegistry()

    class RuntimeProvider:
        async def authenticate(self, *, token, headers=None, metadata=None):
            return None

    provider = RuntimeProvider()
    registry.register_provider("runtime_auth", "beta", provider)

    assert registry.get_runtime_auth_provider("beta") is provider

    with pytest.raises(DuplicatePluginProviderError, match="runtime_auth provider 'beta' is already registered"):
        registry.register_provider("runtime_auth", "beta", provider)
    with pytest.raises(DuplicatePluginProviderError, match="runtime_auth provider 'default' is already registered"):
        registry.register_provider("runtime_auth", "default", RuntimeProvider())


def test_missing_configured_provider_error_lists_available_defaults():
    registry = PluginRegistry()

    with pytest.raises(PluginProviderNotFoundError) as exc_info:
        registry.validate_provider_selection(PluginProviderSelection(runtime_auth_provider="noop"))

    assert str(exc_info.value) == (
        "Configured runtime_auth provider 'noop' is not registered. Available runtime_auth providers: default."
    )


def test_scope_path_contract_rejects_mixed_providers():
    root = ScopeOption(
        ref=ScopeRef(provider="alpha", scope_type="account", scope_id="acct_1"),
        display_name="Account",
    )
    child = ScopeOption(
        ref=ScopeRef(provider="beta", scope_type="location", scope_id="loc_1"),
        display_name="Location",
    )

    with pytest.raises(ValidationError, match="all scope path segments must use the same provider"):
        ScopePath(segments=(root, child))


def test_scope_directory_loading_error_rejects_non_positive_retry_and_preserves_partial_options():
    option = ScopeOption(
        ref=ScopeRef(provider="alpha", scope_type="account", scope_id="acct_1"),
        display_name="Account",
    )

    error = ScopeDirectoryLoadingError(partial_options=(option,), retry_after_seconds=0.5)

    assert error.partial_options == (option,)
    assert error.retry_after_seconds == 0.5
    with pytest.raises(ValueError, match="retry_after_seconds must be positive"):
        ScopeDirectoryLoadingError(retry_after_seconds=0)
