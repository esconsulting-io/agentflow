"""Network boundary for the service-free test tiers (TEST-4, roadmap C30).

Unit and component tests may connect only to loopback. A test that reaches a
real provider, webhook or package index passes online, fails offline, and can
send keys from a contributor's environment; pytest-socket turns that into an
immediate ``SocketConnectBlockedError`` naming the host.

Fake the remote side at its seam (``tests/fixtures/fake_llm.py`` for LLM
providers, ``httpx.MockTransport`` / ``respx`` for HTTP). A test that genuinely
needs another host belongs in ``tests/integration``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

LOOPBACK_HOSTS = ["127.0.0.1", "::1"]


def restrict_to_loopback(items: list[pytest.Item], tier_root: Path) -> None:
    """Mark every collected test under ``tier_root`` as loopback-only."""
    marker = pytest.mark.allow_hosts(LOOPBACK_HOSTS)
    for item in items:
        if item.path.is_relative_to(tier_root) and item.get_closest_marker("allow_hosts") is None:
            item.add_marker(marker)
