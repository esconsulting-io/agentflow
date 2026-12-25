from unittest.mock import AsyncMock

from agentflow_core.budget import user_settings


async def test_list_user_monthly_budgets_empty_filter_does_not_run_unfiltered_query(monkeypatch):
    get_database = AsyncMock()
    monkeypatch.setattr(user_settings, "get_database", get_database)

    assert await user_settings.list_user_monthly_budgets([]) == {}
    get_database.assert_not_awaited()
