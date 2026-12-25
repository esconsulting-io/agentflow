"""One installation roster drives migrations, readiness and business workers."""

import sys
from types import ModuleType
from unittest.mock import Mock

import pytest

from agentflow_core.extensions.tenant_discovery import TENANT_DISCOVERY_PROVIDER_ENV
from agentflow_core.tenant_discovery import resolve_business_tenants, resolve_tenants


@pytest.fixture
def provider(monkeypatch):
    module = ModuleType("test_installation_tenants")
    module.discover = Mock(return_value=["site_a", "site_b"])
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return module.discover


def configuration(**overrides):
    return {TENANT_DISCOVERY_PROVIDER_ENV: "test_installation_tenants:discover", **overrides}


def test_extension_roster_is_shared_and_readiness_is_excluded(provider):
    env = configuration(DB_HEALTHCHECK_DATABASE="site_a")
    assert resolve_tenants(env) == ["site_a", "site_b"]
    assert resolve_business_tenants(env) == ["site_b"]
    provider.assert_called_with(env)


def test_explicit_provisioning_target_works_without_registry(provider):
    provider.side_effect = OSError("unavailable")
    assert resolve_tenants(configuration(TENANT="new_site")) == ["new_site"]
    provider.assert_not_called()


@pytest.mark.parametrize("name", ["TENANT_NAMES", "TENANT_DATABASES"])
def test_registry_and_static_rosters_are_exclusive(provider, name):
    with pytest.raises(ValueError, match="cannot be combined"):
        resolve_tenants(configuration(**{name: "site_a"}))
    provider.assert_not_called()


@pytest.mark.parametrize(
    "result",
    [["site_a", "site_a"], ["Site_A"], [" site_a"], ["postgres"], ["agentflow_control"], [42], ("site_a",), None],
)
def test_provider_contract_is_exact(provider, result):
    provider.return_value = result
    with pytest.raises(ValueError):
        resolve_tenants(configuration())


def test_registry_failure_never_falls_back_to_catalog(provider):
    provider.side_effect = OSError("registry unavailable")
    catalog = Mock(return_value=["unadmitted"])
    with pytest.raises(OSError):
        resolve_tenants(configuration(), tenant_discoverer=catalog)
    catalog.assert_not_called()


def test_provider_empty_roster_is_authoritative(provider):
    provider.return_value = []
    assert resolve_tenants(configuration(), tenant_discoverer=Mock(side_effect=AssertionError)) == []


def test_local_single_tenant_has_no_extension_dependency():
    assert resolve_tenants({"TENANT": "local"}) == ["local"]


@pytest.mark.parametrize("path", ["bad:path:more", "bad.path", " module:call", "module:call()"])
def test_provider_path_is_exact(path):
    with pytest.raises(ValueError, match="module:function"):
        resolve_tenants({TENANT_DISCOVERY_PROVIDER_ENV: path})
