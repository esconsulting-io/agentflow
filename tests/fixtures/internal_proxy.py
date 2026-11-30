"""Installation-owned service identity for local delegated execution fixtures."""

from framework.extensions.contracts import AgentFlowExtension
from framework.extensions.registry import extension_registry


def internal_proxy_available() -> bool:
    return True


extension = AgentFlowExtension(
    id="test-internal-proxy", version="1.0.0", internal_proxy_available=internal_proxy_available
)


def configure_test_internal_proxy(monkeypatch, *, available: bool = True) -> None:
    monkeypatch.setattr(extension_registry, "internal_proxy_available", lambda: available)
