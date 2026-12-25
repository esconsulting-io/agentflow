from pydantic import ValidationError
import pytest

from agentflow_core.plugins import (
    AuthPrincipal,
    DuplicatePluginProviderError,
    ScopeDirectoryLoadingError,
    ScopeOption,
    ScopePath,
    ScopeRef,
)
from agentflow_core.plugins.registry import (
    InvalidPluginProviderError,
    PluginProviderNotFoundError,
    PluginProviderSelection,
    PluginRegistry,
)


async def test_default_providers_keep_tenant_only_behavior_available():
    registry = PluginRegistry()
    registry.validate_provider_selection(PluginProviderSelection())

    assert {kind: tuple(providers) for kind, providers in registry.snapshot().items()} == {
        "admin_auth": ("default",),
        "machine_auth": ("default",),
        "runtime_auth": ("default",),
        "scope_directory": ("default",),
        "scope_resolver": ("default",),
        "tenant_mapping": ("default",),
    }

    principal = AuthPrincipal(provider="agentflow", issuer="https://issuer.example", subject="auth0|user")
    scope = ScopeRef(provider="agentflow", scope_type="tenant", scope_id="tenant_a")

    assert await registry.get_admin_auth_provider("default").authenticate(token=None) is None
    assert await registry.get_machine_auth_provider("default").authenticate(token="external-token") is None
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


@pytest.mark.parametrize("kind", ["machine_auth", "runtime_auth"])
def test_missing_configured_provider_error_lists_available_defaults(kind):
    registry = PluginRegistry()

    with pytest.raises(PluginProviderNotFoundError) as exc_info:
        registry.validate_provider_selection(PluginProviderSelection(**{f"{kind}_provider": "noop"}))

    assert str(exc_info.value) == (
        f"The provider in AGENTFLOW_{kind.upper()}_PROVIDER is not registered. Available {kind} providers: default."
    )


class _AuthProvider:
    async def authenticate(self, *, token, headers=None, metadata=None):
        return None


def _matching_provider(supports) -> _AuthProvider:
    provider = _AuthProvider()
    provider.supports = supports
    return provider


def _supports(*, token, unverified_claims):
    return unverified_claims is None


def _supports_without_claims(token):
    return token == "machine"


async def _async_supports(*, token, unverified_claims):
    return True


class _AsyncCallable:
    async def __call__(self, *, token, unverified_claims):
        return True


@pytest.mark.parametrize(
    "supports, message",
    [
        (_async_supports, "must be synchronous"),
        (_AsyncCallable(), "must be synchronous"),
        (None, "must be a method"),
        (True, "must be a method"),
        (_supports_without_claims, "must accept the keyword arguments token and unverified_claims"),
    ],
    ids=["async-def", "async-call", "none", "bool", "other-arguments"],
)
def test_a_machine_provider_whose_supports_could_never_answer_is_refused_at_registration(supports, message):
    registry = PluginRegistry()

    with pytest.raises(InvalidPluginProviderError, match=f"'acme-machines': supports {message}"):
        registry.register_provider("machine_auth", "acme-machines", _matching_provider(supports))


@pytest.mark.protected_behavior("two-custom-auth-providers-need-supports")
def test_custom_admin_and_machine_providers_need_supports_to_tell_their_tokens_apart():
    registry = PluginRegistry()
    registry.register_provider("admin_auth", "acme-sso", _AuthProvider())
    registry.register_provider("machine_auth", "plain", _AuthProvider())
    registry.register_provider("machine_auth", "matching", _matching_provider(_supports))

    with pytest.raises(InvalidPluginProviderError) as error:
        registry.validate_provider_selection(
            PluginProviderSelection(admin_auth_provider="acme-sso", machine_auth_provider="plain")
        )

    assert "AGENTFLOW_ADMIN_AUTH_PROVIDER='acme-sso'" in str(error.value)
    assert "AGENTFLOW_MACHINE_AUTH_PROVIDER='plain'" in str(error.value)
    registry.validate_provider_selection(
        PluginProviderSelection(admin_auth_provider="acme-sso", machine_auth_provider="matching")
    )
    registry.validate_provider_selection(PluginProviderSelection(machine_auth_provider="plain"))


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
