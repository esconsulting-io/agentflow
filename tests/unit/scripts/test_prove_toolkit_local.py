import pytest

from framework.tools.discovery import ToolDiscoveryError, ToolDiscoveryResult
from scripts import prove_toolkit_local

pytestmark = pytest.mark.unit


def test_load_runtime_raises_toolkit_discovery_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agents.register_agent_implementations", lambda: None)
    monkeypatch.setattr("framework.tools.discovery.import_internal_capability_modules", lambda: None)
    monkeypatch.setattr("framework.tools.discovery.import_tool_modules", lambda _package: None)

    def import_toolkit_modules(*, raise_on_failure: bool = True) -> ToolDiscoveryResult:
        assert raise_on_failure is False
        return ToolDiscoveryResult(
            loaded_modules=[],
            failed_modules={"toolkits.broken.TOOLKIT": "RuntimeError: boom"},
        )

    monkeypatch.setattr("framework.toolkits.discovery.import_toolkit_modules", import_toolkit_modules)

    with pytest.raises(ToolDiscoveryError, match="toolkits.broken.TOOLKIT"):
        prove_toolkit_local._load_runtime()
