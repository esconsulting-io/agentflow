from pydantic import ValidationError
import pytest

from framework.plugins import (
    AuthPrincipal,
    DuplicatePluginProviderError,
    PluginProviderNotFoundError,
    PluginProviderSelection,
    PluginRegistry,
    ScopeOption,
    ScopePath,
    ScopeRef,
)
from framework.plugins.defaults import SYNCLY_ADMIN_PROVIDER_ID, register_default_providers

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_default_providers_keep_tenant_only_behavior_available():
    registry = PluginRegistry()
    register_default_providers(registry)
    registry.validate_provider_selection(PluginProviderSelection())

    assert registry.providers_by_kind() == {
        "admin_auth": ("default", "noop", "syncly"),
        "runtime_auth": ("default", "noop"),
        "scope_directory": ("default", "noop"),
        "scope_resolver": ("default", "noop"),
        "tenant_mapping": ("default", "noop"),
    }

    principal = AuthPrincipal(provider="agentflow", issuer="https://issuer.example", subject="auth0|user")
    scope = ScopeRef(provider="agentflow", scope_type="tenant", scope_id="tenant_a")

    assert await registry.get_admin_auth_provider("default").authenticate(token=None) is None
    assert await registry.get_admin_auth_provider(SYNCLY_ADMIN_PROVIDER_ID).authenticate(token=None) is None
    assert await registry.get_runtime_auth_provider("noop").authenticate(token="external-token") is None
    assert await registry.get_scope_directory_provider("default").list_scope_options(principal=principal) == ()
    assert await registry.get_scope_resolver("default").resolve_scope_path(principal=principal, scope=scope) is None
    assert await registry.get_tenant_mapping_provider("default").resolve_tenant_mapping(principal=principal) is None


def test_deprecated_syncly_admin_provider_is_a_noop_compatibility_selection():
    registry = PluginRegistry()
    register_default_providers(registry)

    registry.validate_provider_selection(PluginProviderSelection(admin_auth_provider=SYNCLY_ADMIN_PROVIDER_ID))

    assert registry.list_provider_ids("admin_auth") == ("default", "noop", "syncly")


def test_registry_lists_provider_ids_deterministically_and_rejects_duplicates():
    registry = PluginRegistry()

    class RuntimeProvider:
        async def authenticate(self, *, token, headers=None, metadata=None):
            return None

    provider = RuntimeProvider()
    registry.register_runtime_auth_provider("beta", provider)
    registry.register_runtime_auth_provider("alpha", RuntimeProvider())

    assert registry.list_provider_ids("runtime_auth") == ("alpha", "beta")
    assert registry.get_runtime_auth_provider("beta") is provider

    with pytest.raises(DuplicatePluginProviderError, match="runtime_auth provider 'beta' is already registered"):
        registry.register_runtime_auth_provider("beta", RuntimeProvider())


def test_missing_configured_provider_error_lists_available_defaults():
    registry = PluginRegistry()
    register_default_providers(registry)

    with pytest.raises(PluginProviderNotFoundError) as exc_info:
        registry.validate_provider_selection(PluginProviderSelection(runtime_auth_provider="external"))

    assert str(exc_info.value) == (
        "Configured runtime_auth provider 'external' is not registered. "
        "Available runtime_auth providers: default, noop."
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


def test_default_provider_registration_is_idempotent():
    registry = PluginRegistry()

    register_default_providers(registry)
    register_default_providers(registry)

    assert registry.list_provider_ids("tenant_mapping") == ("default", "noop")
