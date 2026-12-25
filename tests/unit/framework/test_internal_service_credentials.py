import pytest

from agentflow_core.content_sources.registry import DuplicateExtensionError, ExtensionRegistry, LoadedExtension
from agentflow_core.extensions.contracts import AgentFlowExtension


def test_internal_proxy_capability_has_one_live_owner(monkeypatch):
    registry = ExtensionRegistry()
    monkeypatch.setenv("INTERNAL_API_TOKEN", "unowned")
    assert not registry.internal_proxy_available()
    enabled = False
    owner = AgentFlowExtension(id="first", version="1.0.0", internal_proxy_available=lambda: enabled)
    registry.register(LoadedExtension("first", owner))
    assert not registry.internal_proxy_available()
    enabled = True
    assert registry.internal_proxy_available()
    with pytest.raises(DuplicateExtensionError, match="one extension"):
        registry.register(
            LoadedExtension(
                "second", AgentFlowExtension(id="second", version="1.0.0", internal_proxy_available=lambda: False)
            )
        )
    assert registry.internal_proxy_available()
