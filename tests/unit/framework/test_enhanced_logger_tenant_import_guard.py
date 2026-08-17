import sys
import types

import pytest

from framework.logging.enhanced_logger import DatadogHandler

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_get_tenant_returns_value_when_connection_module_provides_getter(monkeypatch: pytest.MonkeyPatch):
    fake_connection = types.ModuleType("framework.database.connection")
    fake_connection.get_current_tenant = lambda: "tenant-alpha"

    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "framework.database.connection", fake_connection)
        assert DatadogHandler._get_tenant() == "tenant-alpha"


@pytest.mark.parametrize("exc_type", [ValueError, TypeError, RuntimeError])
def test_get_tenant_swallows_runtime_errors_from_getter(monkeypatch: pytest.MonkeyPatch, exc_type: type[Exception]):
    fake_connection = types.ModuleType("framework.database.connection")

    def _raise() -> str:
        raise exc_type("boom")

    fake_connection.get_current_tenant = _raise
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "framework.database.connection", fake_connection)
        assert DatadogHandler._get_tenant() is None


def test_get_tenant_swallows_import_error_for_missing_getter(monkeypatch: pytest.MonkeyPatch):
    # Simulate partially initialized module where get_current_tenant is not yet bound.
    fake_connection = types.ModuleType("framework.database.connection")

    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "framework.database.connection", fake_connection)
        assert DatadogHandler._get_tenant() is None
