from unittest.mock import AsyncMock

import pytest

from framework.services import user_budget_service


@pytest.mark.asyncio
async def test_list_user_monthly_budgets_empty_filter_does_not_run_unfiltered_query(monkeypatch):
    get_database = AsyncMock()
    monkeypatch.setattr(user_budget_service, "get_database", get_database)

    assert await user_budget_service.list_user_monthly_budgets([]) == {}
    get_database.assert_not_awaited()
