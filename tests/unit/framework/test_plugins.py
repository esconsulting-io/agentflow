import sys

from pydantic import ValidationError
import pytest

from framework.plugins import (
    AuthPrincipal,
    DuplicatePluginProviderError,
    ExtensionReadinessError,
    PluginModuleLoadError,
    PluginProviderNotFoundError,
    PluginProviderSelection,
    PluginRegistry,
    ScopeOption,
    ScopePath,
    ScopeRef,
    import_plugin_modules,
    load_configured_plugins,
    plugin_registry,
    register_agent_tool_defaults,
    register_extension_readiness_check,
)
from framework.plugins.contributions import extension_contribution_registry
from framework.plugins.defaults import SYNCLY_ADMIN_PROVIDER_ID, register_default_providers

pytestmark = pytest.mark.unit


def _remove_modules(module_prefix: str) -> None:
    for name in list(sys.modules):
        if name == module_prefix or name.startswith(f"{module_prefix}."):
            sys.modules.pop(name, None)


@pytest.fixture(autouse=True)
def restore_plugin_registry():
    snapshot = plugin_registry.snapshot()
    contribution_snapshot = extension_contribution_registry.snapshot()
    try:
        yield
    finally:
        plugin_registry.restore(snapshot)
        extension_contribution_registry.restore(contribution_snapshot)


@pytest.mark.asyncio
async def test_default_providers_keep_tenant_only_behavior_available():
    registry = PluginRegistry()

    result = load_configured_plugins(
        module_names=[],
        provider_selection=PluginProviderSelection(),
        registry=registry,
        raise_on_failure=True,
    )

    assert result.loaded_modules == ()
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

    load_configured_plugins(
        module_names=[],
        provider_selection=PluginProviderSelection(admin_auth_provider=SYNCLY_ADMIN_PROVIDER_ID),
        registry=registry,
        raise_on_failure=True,
    )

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

    with pytest.raises(PluginProviderNotFoundError) as exc_info:
        load_configured_plugins(
            module_names=[],
            provider_selection=PluginProviderSelection(runtime_auth_provider="external"),
            registry=registry,
            raise_on_failure=True,
        )

    assert str(exc_info.value) == (
        "Configured runtime_auth provider 'external' is not registered. "
        "Available runtime_auth providers: default, noop."
    )


@pytest.mark.asyncio
async def test_load_configured_plugin_module_registers_provider(tmp_path, monkeypatch):
    package_root = tmp_path / "sample_plugin"
    package_root.mkdir()
    (package_root / "__init__.py").write_text("", encoding="utf-8")
    (package_root / "providers.py").write_text(
        """
from framework.plugins import AuthPrincipal, register_runtime_auth_provider


class SampleRuntimeAuthProvider:
    async def authenticate(self, *, token, headers=None, metadata=None):
        return AuthPrincipal(
            provider="sample",
        issuer="https://issuer.example",
            subject=token or "anonymous",
            user_id="sample-user",
        )


register_runtime_auth_provider("sample", SampleRuntimeAuthProvider())
""".lstrip(),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    plugin_registry.clear()

    try:
        result = load_configured_plugins(
            module_names=["sample_plugin.providers"],
            provider_selection=PluginProviderSelection(runtime_auth_provider="sample"),
            raise_on_failure=True,
        )

        assert result.loaded_modules == ("sample_plugin.providers",)
        principal = await plugin_registry.get_runtime_auth_provider("sample").authenticate(token="runtime-subject")
        assert principal == AuthPrincipal(
            provider="sample",
            issuer="https://issuer.example",
            subject="runtime-subject",
            user_id="sample-user",
        )
    finally:
        _remove_modules("sample_plugin")


def test_import_plugin_modules_reports_or_raises_failures(tmp_path, monkeypatch):
    package_root = tmp_path / "broken_plugin"
    package_root.mkdir()
    (package_root / "__init__.py").write_text("", encoding="utf-8")
    (package_root / "providers.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    result = import_plugin_modules(["broken_plugin.providers"], raise_on_failure=False)
    assert result.loaded_modules == ()
    assert result.failed_modules == {"broken_plugin.providers": "RuntimeError: boom"}

    with pytest.raises(PluginModuleLoadError, match="broken_plugin.providers: RuntimeError: boom"):
        import_plugin_modules(["broken_plugin.providers"], raise_on_failure=True)

    _remove_modules("broken_plugin")


@pytest.mark.parametrize(
    ("customer", "agent_name", "tool_name"),
    (("syncly", "SynclyAgent", "syncly_lookup"), ("xplor", "XplorAgent", "xplor_lookup")),
)
def test_customer_compositions_load_independently(tmp_path, monkeypatch, customer, agent_name, tool_name):
    module_name = f"{customer}_extension"
    (tmp_path / f"{module_name}.py").write_text(
        f'''from framework.plugins import register_agent_tool_defaults, register_extension_readiness_check

register_agent_tool_defaults("{agent_name}", {{"{tool_name}"}})
register_extension_readiness_check("{customer}.configuration", lambda: None)
''',
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    try:
        result = load_configured_plugins(module_names=[module_name], provider_selection=PluginProviderSelection())

        assert result.loaded_modules == (module_name,)
        extension_contribution_registry.validate_agent_tool_defaults(
            registered_agent_names={agent_name},
            registered_tool_names={tool_name},
        )
    finally:
        _remove_modules(module_name)


def test_extension_readiness_failure_is_redacted():
    def fail_readiness() -> None:
        raise RuntimeError("Authorization: Bearer customer-secret-token")

    register_extension_readiness_check("customer.credentials", fail_readiness)

    with pytest.raises(ExtensionReadinessError) as exc_info:
        load_configured_plugins(module_names=[], provider_selection=PluginProviderSelection())

    assert "customer.credentials" in str(exc_info.value)
    assert "customer-secret-token" not in str(exc_info.value)


def test_extension_default_registration_is_idempotent_for_one_module():
    register_agent_tool_defaults("CustomerAgent", {"customer_lookup"})
    register_agent_tool_defaults("CustomerAgent", {"customer_lookup"})

    assert extension_contribution_registry.agent_tool_defaults() == {"CustomerAgent": frozenset({"customer_lookup"})}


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
