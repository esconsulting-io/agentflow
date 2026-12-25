from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from agentflow_core.budget.initialization_status import inspect_budget_initialization
from agentflow_core.budget.providers import tenant_budget_context


async def inspect(sessions, authority=None, **kwargs):
    return await inspect_budget_initialization(
        sessions,
        context=tenant_budget_context("budget-disposable"),
        environment="test",
        period_start=datetime.now(timezone.utc).date().replace(day=1),
        live_reader=authority.read if authority else None,
        **kwargs,
    )


async def test_unavailable_database_is_not_absent_state():
    from agentflow_core.database.connection import tenant_context

    @asynccontextmanager
    async def unavailable():
        raise ConnectionError("database unavailable")
        yield  # pragma: no cover

    async with tenant_context("budget-disposable"):
        status = await inspect(unavailable)
    assert status.policy_state is None
    assert (status.authority_state, status.reason, status.ready) == ("unavailable", "database_unavailable", False)


async def test_wrong_tenant_context_is_rejected_before_io(monkeypatch):
    from agentflow_core.database.connection import tenant_context

    sessions = AsyncMock()
    async with tenant_context("other-tenant"):
        with pytest.raises(ValueError, match="active tenant"):
            await inspect(sessions)
    sessions.assert_not_called()


async def test_permission_failure_is_not_missing_policy(monkeypatch):
    from sqlalchemy.exc import DBAPIError

    from agentflow_core.database.connection import tenant_context

    class Denied(Exception):
        sqlstate = "42501"

    @asynccontextmanager
    async def denied():
        raise DBAPIError("SELECT", {}, Denied())
        yield  # pragma: no cover

    async with tenant_context("budget-disposable"):
        status = await inspect(denied)
    assert (status.policy_state, status.reason, status.ready) == (None, "permission_denied", False)
