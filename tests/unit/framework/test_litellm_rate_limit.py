from __future__ import annotations

import pytest

from agentflow_core.context.tool_context import clear_context, set_auth_principal
from agentflow_core.llm import counter_redis, litellm_service
from agentflow_core.llm.litellm_service import LLMRateLimitExceeded, admit_llm_request
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.redis_scripts import RegisteredScriptRedis

_ALICE_USER_ID = canonical_test_user_id("auth0|alice")


@pytest.fixture(autouse=True)
def _isolate_rate_limit_state(monkeypatch):
    clear_context()
    set_auth_principal(authenticated_principal_fixture(user_id="auth0|alice", tenant_name="tenant-a"))
    monkeypatch.setattr("agentflow_core.config.settings.LLM_RATE_LIMIT_RPM_PER_TENANT", None)
    monkeypatch.setattr("agentflow_core.config.settings.LLM_RATE_LIMIT_RPM_PER_USER", None)
    monkeypatch.setattr(counter_redis, "get_llm_counter_redis", lambda: None)
    yield
    clear_context()


class _RateLimitRedis(RegisteredScriptRedis):
    def __init__(self) -> None:
        self.store: dict[str, int] = {}

    async def eval(self, _script: str, _numkeys: int, key: str, _window: int) -> int:
        self.store[key] = self.store.get(key, 0) + 1
        return self.store[key]

    async def ttl(self, _key: str) -> int:
        return 60

    async def decr(self, key: str) -> int:
        self.store[key] = self.store.get(key, 0) - 1
        return self.store[key]

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)


async def test_preflight_uses_authenticated_user_id(monkeypatch):
    redis = _RateLimitRedis()
    set_auth_principal(authenticated_principal_fixture(user_id="auth0|subject-user", tenant_name="tenant-a"))
    monkeypatch.setattr("agentflow_core.config.settings.LLM_RATE_LIMIT_RPM_PER_USER", 1)

    monkeypatch.setattr(counter_redis, "get_llm_counter_redis", lambda: redis)
    await admit_llm_request("tenant-a")

    expected = canonical_test_user_id("auth0|subject-user")
    # Monetary admission happens at dispatch arming, not RPM preflight: only the user's RPM counter moved.
    [key] = redis.store
    assert key.startswith(f"rate_limit:llm:user:tenant-a:{expected}:")


async def test_rate_limit_blocks_and_rolls_back_user_capacity(monkeypatch):
    redis = _RateLimitRedis()
    monkeypatch.setattr("agentflow_core.config.settings.LLM_RATE_LIMIT_RPM_PER_TENANT", 1)
    monkeypatch.setattr("agentflow_core.config.settings.LLM_RATE_LIMIT_RPM_PER_USER", 2)

    monkeypatch.setattr(counter_redis, "get_llm_counter_redis", lambda: redis)
    await admit_llm_request("tenant-a")
    with pytest.raises(LLMRateLimitExceeded) as exc_info:
        await admit_llm_request("tenant-a")

    assert exc_info.value.scope == "tenant"
    with pytest.raises(LLMRateLimitExceeded):
        await admit_llm_request("tenant-a")


async def test_configured_rate_limit_requires_shared_redis(monkeypatch):
    monkeypatch.setattr("agentflow_core.config.settings.LLM_RATE_LIMIT_RPM_PER_TENANT", 1)
    with pytest.raises(litellm_service.BudgetEnforcementUnavailable, match="REDIS_URL"):
        await admit_llm_request("tenant-a")


def _prepare_stream_span(response_metadata: dict, name: str) -> dict:
    spans = response_metadata["_trace_diagnostics"]["prepare_model_stream"]["spans"]
    matches = [span for span in spans if span["name"] == name]
    assert len(matches) == 1, f"expected exactly one {name!r} span, got {[span['name'] for span in spans]}"
    return matches[0]


async def test_rate_limit_reservation_trace_survives_admit_and_block(monkeypatch):
    """``rate_limit_reservation`` is a contention probe: it reads 0ms whenever
    no limit is configured (``_check_llm_rate_limit_for_user`` returns without
    touching Redis), and it is the only per-request record of how long the
    shared RPM allocation took to acquire once a limit *is* configured. It
    therefore has to survive both outcomes — admitted and rejected — because a
    probe that disappears exactly when the limiter bites is worthless.
    """
    redis = _RateLimitRedis()
    monkeypatch.setattr("agentflow_core.config.settings.LLM_RATE_LIMIT_RPM_PER_TENANT", 1)
    monkeypatch.setattr(counter_redis, "get_llm_counter_redis", lambda: redis)
    admitted: dict = {}
    await admit_llm_request("tenant-a", response_metadata=admitted)

    admitted_span = _prepare_stream_span(admitted, "rate_limit_reservation")
    assert admitted_span["input"]["tenant_limit_enabled"] is True
    assert admitted_span["result"]["reserved"] is True
    assert admitted_span["success"] is True

    # Second request in the same window exceeds the tenant's RPM of 1.
    blocked: dict = {}
    with pytest.raises(LLMRateLimitExceeded):
        await admit_llm_request("tenant-a", response_metadata=blocked)

    blocked_span = _prepare_stream_span(blocked, "rate_limit_reservation")
    assert blocked_span["success"] is False
    assert blocked_span["error_type"] == "LLMRateLimitExceeded"
    assert blocked_span["result"] == {}
