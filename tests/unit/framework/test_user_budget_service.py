from unittest.mock import AsyncMock

import pytest

from framework.services import user_budget_service


@pytest.mark.asyncio
async def test_list_user_monthly_budgets_empty_filter_does_not_run_unfiltered_query(monkeypatch):
    get_database = AsyncMock()
    monkeypatch.setattr(user_budget_service, "get_database", get_database)

    assert await user_budget_service.list_user_monthly_budgets([]) == {}
    get_database.assert_not_awaited()


def test_user_budget_cache_evicts_least_recently_used_entry() -> None:
    cache = user_budget_service._cache
    cache.clear()
    try:
        for index in range(user_budget_service._CACHE_MAX_ENTRIES):
            cache.set(("tenant-a", f"user-{index}"), None)

        # ``None`` is the inherit-the-default answer, so this has to read as a
        # hit rather than a miss — and it promotes user-0 out of eviction range.
        assert cache.get(("tenant-a", "user-0")) is None

        cache.set(("tenant-a", "user-new"), 10.0)

        assert ("tenant-a", "user-0") in cache
        assert ("tenant-a", "user-1") not in cache
        assert len(cache) == user_budget_service._CACHE_MAX_ENTRIES
    finally:
        cache.clear()
