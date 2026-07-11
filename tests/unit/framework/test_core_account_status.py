from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from framework.context.tool_context import clear_context
from framework.utils.shared_cache import SharedCache
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_core_account_unprovisioned_cache_emits_domain_observability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import framework.utils.core_account_status as core_account_status

    metric_calls: list[tuple[str, list[str] | None]] = []
    logger = MagicMock()

    def record_increment(metric: str, tags: list[str] | None = None) -> None:
        metric_calls.append((metric, tags))

    clear_context()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-a"))
    monkeypatch.setattr("config.settings.REDIS_URL", "", raising=False)
    monkeypatch.setattr(
        core_account_status,
        "_core_no_account_cache",
        SharedCache(cache_name="core_no_account_observability_test", ttl_sec=60),
    )
    monkeypatch.setattr(core_account_status, "safe_increment", record_increment)
    monkeypatch.setattr(core_account_status, "logger", logger)

    try:
        await core_account_status.remember_core_account_unprovisioned()
        assert await core_account_status.is_core_account_unprovisioned() is True
    finally:
        clear_context()

    assert metric_calls == [
        ("core_account.unprovisioned_cache", ["event:remember", "scope:tenant_user"]),
        ("core_account.unprovisioned_cache", ["event:hit", "scope:tenant_user"]),
    ]
    logger.info.assert_called_once_with(
        "Remembered Core no-account result for the current user",
        event="core_account.unprovisioned_cache.remembered",
        data={"scope": "tenant_user", "ttl_sec": 600},
    )
