"""Failed startup never publishes a usable pool; rollout can keep chat available."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from framework.budget import funder_runtime as runtime
from framework.budget.funder_authority import AuthorityUnavailable


@pytest.fixture
def isolated_runtime(monkeypatch):
    monkeypatch.setattr(runtime, "_authority", None)
    monkeypatch.setattr(runtime, "_pool_owner", None)
    monkeypatch.setattr(runtime, "_reconnect_after", 0)
    monkeypatch.setattr(runtime.config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr(runtime.config, "REDIS_URL", "redis://unused:6379")
    authority = object()
    owner = MagicMock(__aenter__=AsyncMock(return_value=authority), __aexit__=AsyncMock())
    connect = MagicMock(return_value=owner)
    monkeypatch.setattr(runtime.FunderRedisAuthority, "connect", connect)
    return authority, owner, connect


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("available", [False, True])
async def test_startup_logs_config_separately_from_redis_readiness(isolated_runtime, monkeypatch, enabled, available):
    _, owner, _ = isolated_runtime
    logger = MagicMock()
    monkeypatch.setattr(runtime, "get_logger", lambda: logger)
    monkeypatch.setattr(runtime.config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", enabled)
    if not available:
        owner.__aenter__.side_effect = AuthorityUnavailable("Redis unavailable")
    if enabled and not available:
        with pytest.raises(AuthorityUnavailable):
            await runtime.start_funder_runtime()
    else:
        await runtime.start_funder_runtime()
    events = {call.kwargs["event"]: call.kwargs["data"] for call in logger.method_calls}
    assert events["chat_budget_enforcement_configured"]["chat_budget_enforcement_enabled"] is enabled
    state_event = "chat_budget_runtime_ready" if available else "chat_budget_runtime_unavailable"
    assert events[state_event]["chat_budget_enforcement_enabled"] is enabled
    assert events[state_event]["redis_ready"] is available
    await runtime.close_funder_runtime()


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


@pytest.mark.asyncio
async def test_unenforced_startup_failure_retries_with_bounded_cooldown(isolated_runtime, monkeypatch):
    authority, owner, connect = isolated_runtime
    monkeypatch.setattr(runtime.config, "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED", False)
    monkeypatch.setattr(runtime.time, "monotonic", lambda: 100)
    owner.__aenter__.side_effect = AuthorityUnavailable("Redis unavailable")
    await runtime.start_funder_runtime()
    assert runtime._pool_owner is None
    with pytest.raises(AuthorityUnavailable):
        await runtime.recover_runtime_authority()
    with pytest.raises(AuthorityUnavailable):
        await runtime.recover_runtime_authority()
    assert connect.call_count == 2
    owner.__aenter__.side_effect = None
    monkeypatch.setattr(runtime.time, "monotonic", lambda: 131)
    assert await runtime.recover_runtime_authority() is authority
    assert await runtime.recover_runtime_authority() is authority
    assert connect.call_count == 3
    await runtime.close_funder_runtime()
