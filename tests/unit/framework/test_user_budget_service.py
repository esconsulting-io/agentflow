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
    user_budget_service._cache.clear()
    try:
        for index in range(user_budget_service._CACHE_MAX_ENTRIES):
            user_budget_service._cache_put(("tenant-a", f"user-{index}"), None)

        hit, _ = user_budget_service._cache_get(("tenant-a", "user-0"))
        assert hit is True

        user_budget_service._cache_put(("tenant-a", "user-new"), 10.0)

        assert ("tenant-a", "user-0") in user_budget_service._cache
        assert ("tenant-a", "user-1") not in user_budget_service._cache
        assert len(user_budget_service._cache) == user_budget_service._CACHE_MAX_ENTRIES
    finally:
        user_budget_service._cache.clear()
