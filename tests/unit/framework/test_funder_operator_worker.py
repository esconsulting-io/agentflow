"""The QA operator worker loads scope contributions and only the financial lane."""

from argparse import Namespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from scripts import recover_funder_authority as operator


@pytest.mark.asyncio
async def test_worker_loads_extensions_and_limits_tenant_discovery(monkeypatch):
    loaded = MagicMock()

    async def financial_worker(redis_url, tenants):
        loaded.assert_called_once_with()
        assert redis_url == "redis://unused:6379"
        assert tuple(tenants()) == ("qa-only",)

    worker = AsyncMock(side_effect=financial_worker)
    monkeypatch.setattr("framework.extensions.loader.load_configured_extensions", loaded)
    monkeypatch.setattr("framework.workers.funder_recovery_worker.run_funder_recovery_worker", worker)
    monkeypatch.setattr(operator, "REDIS_URL", "redis://unused:6379")
    database = AsyncMock(side_effect=AssertionError("operator must not open a generic database lane"))
    monkeypatch.setattr(operator, "get_database", database)
    await operator.run(Namespace(action="worker", tenant="qa-only"))
    worker.assert_awaited_once()
    database.assert_not_awaited()


@pytest.mark.asyncio
async def test_extension_failure_prevents_worker_start(monkeypatch):
    monkeypatch.setattr(
        "framework.extensions.loader.load_configured_extensions",
        MagicMock(side_effect=RuntimeError("extension failed")),
    )
    worker = AsyncMock()
    monkeypatch.setattr("framework.workers.funder_recovery_worker.run_funder_recovery_worker", worker)
    with pytest.raises(RuntimeError, match="extension failed"):
        await operator.run(Namespace(action="worker", tenant="qa-only"))
    worker.assert_not_awaited()
