"""Admission is unconditional; failed startup must not publish a usable pool."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from framework.budget import funder_runtime as runtime
from framework.budget.funder_authority import AuthorityUnavailable


@pytest.fixture
def isolated_runtime(monkeypatch):
    monkeypatch.setattr(runtime, "_authority", None)
    monkeypatch.setattr(runtime, "_pool_owner", None)
    monkeypatch.setattr(runtime.config, "REDIS_URL", "redis://unused:6379")
    authority = object()
    owner = MagicMock(__aenter__=AsyncMock(return_value=authority), __aexit__=AsyncMock())
    connect = MagicMock(return_value=owner)
    monkeypatch.setattr(runtime.FunderRedisAuthority, "connect", connect)
    return authority, owner, connect


@pytest.mark.asyncio
async def test_retired_opt_in_cannot_disable_admission(isolated_runtime, monkeypatch):
    authority, owner, connect = isolated_runtime
    monkeypatch.setenv("AGENTFLOW_FUNDER_ADMISSION_ENABLED", "false")
    await runtime.start_funder_runtime()
    assert runtime.runtime_authority() is authority
    connect.assert_called_once()
    await runtime.close_funder_runtime()
    owner.__aexit__.assert_awaited_once_with(None, None, None)


@pytest.mark.asyncio
async def test_single_owner_and_idempotent_shutdown(isolated_runtime):
    authority, owner, connect = isolated_runtime
    await runtime.start_funder_runtime()
    assert runtime.runtime_authority() is authority
    with pytest.raises(RuntimeError, match="already has a lifecycle owner"):
        await runtime.start_funder_runtime()
    connect.assert_called_once()
    await runtime.close_funder_runtime()
    await runtime.close_funder_runtime()
    owner.__aexit__.assert_awaited_once_with(None, None, None)
    with pytest.raises(AuthorityUnavailable, match="not ready"):
        runtime.runtime_authority()


@pytest.mark.asyncio
async def test_failed_connect_can_retry_without_publishing_authority(isolated_runtime):
    authority, owner, _ = isolated_runtime
    owner.__aenter__.side_effect = AuthorityUnavailable("Redis unavailable")
    with pytest.raises(AuthorityUnavailable, match="Redis unavailable"):
        await runtime.start_funder_runtime()
    assert runtime._pool_owner is None
    with pytest.raises(AuthorityUnavailable, match="not ready"):
        runtime.runtime_authority()
    owner.__aenter__.side_effect = None
    await runtime.start_funder_runtime()
    assert runtime.runtime_authority() is authority
    await runtime.close_funder_runtime()


@pytest.mark.asyncio
async def test_shutdown_failure_still_unpublishes_authority(isolated_runtime):
    _, owner, _ = isolated_runtime
    await runtime.start_funder_runtime()
    owner.__aexit__.side_effect = RuntimeError("close failed")
    with pytest.raises(RuntimeError, match="close failed"):
        await runtime.close_funder_runtime()
    assert runtime._pool_owner is None
    with pytest.raises(AuthorityUnavailable, match="not ready"):
        runtime.runtime_authority()
