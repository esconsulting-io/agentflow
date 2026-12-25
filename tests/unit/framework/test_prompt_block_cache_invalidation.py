"""Regression tests for prompt-block cache invalidation contracts.

The catalog endpoints (skills, artifact_types, knowledge_bases_catalog) call
``invalidate_tenant_prompt_block_cache(tenant_id)`` to drop every cached
``<available_*>`` block for a tenant after a catalog mutation. These tests
pin three guarantees that matter for customer-facing behavior:

- Tenant-scoped invalidation drops every cached entry for that tenant
  across all users (not just the admin who made the change).
- Other tenants are untouched.
- User-scoped invalidation still clears only the caller's entries.
- Agent-switch invalidation clears only the target agent on the handling worker.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.context.tool_context import clear_context
from agentflow_core.database.connection import get_current_tenant, set_current_tenant, tenant_context
from agentflow_core.prompts.block_registry import (
    PromptBlockCacheKey,
    PromptBlockRegistration,
    PromptBlockRegistry,
    invalidate_user_prompt_block_cache,
    prompt_block_registry,
)
from agentflow_core.prompts.errors import SkipPromptBlockCache
from agentflow_core.utils.prompt_errors import PromptBlockContractError
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.fixtures.prompt_blocks import prompt_block_row


@pytest.fixture(autouse=True)
def _clean_tool_context():
    clear_context()
    previous_tenant = get_current_tenant()
    set_current_tenant("tenant-a")
    yield
    clear_context()
    set_current_tenant(previous_tenant)


def _seed(registry: PromptBlockRegistry, key: str, content: str = "x") -> None:
    """Insert an entry into the private LRU cache directly.

    We never build a full registration cycle here because the invariants
    under test are purely about structured cache-key matching on
    ``PromptBlockRegistry._cache``; the write side is exercised elsewhere.
    """
    registry._cache[_cache_key(key)] = (content, 0.0, 0.0)


def _cache_key(raw: str) -> PromptBlockCacheKey:
    tenant_id, user_id, agent_name, block_name = raw.split(":", 3)
    if user_id == "user-1":
        user_id = canonical_test_user_id(user_id)
    return PromptBlockCacheKey(
        tenant_id=tenant_id,
        user_id=user_id,
        agent_name=agent_name,
        block_name=block_name,
    )


def _fresh_registry() -> PromptBlockRegistry:
    return PromptBlockRegistry()


def _disable_distributed_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _get_shared_redis() -> None:
        return None

    monkeypatch.setattr("agentflow_core.utils.redis_pool.get_shared_redis", _get_shared_redis)


async def test_prompt_cache_uses_database_tenant_without_tool_context_and_checks_warm_identity(monkeypatch):
    from agentflow_core.config.settings import settings
    from agentflow_core.database.connection import require_resolved_tenant_name

    _disable_distributed_cache(monkeypatch)
    monkeypatch.setattr(settings, "AGENTFLOW_TENANT_ROUTING_MODE", "configured")
    reg = _fresh_registry()
    calls = []

    async def builder() -> str:
        tenant = require_resolved_tenant_name()
        calls.append(tenant)
        return f"private-{tenant}"

    reg._register(PromptBlockRegistration(name="identity", builder=builder, cache_scope="tenant"))

    # Standalone workers bind the database task without a request/tool context.
    for tenant in ("tenant-a", "tenant-b", "tenant-a"):
        async with tenant_context(tenant):
            assert await reg.build_blocks("Agent") == {"identity": f"<identity>\nprivate-{tenant}\n</identity>"}
    assert calls == ["tenant-a", "tenant-b"]

    # Explicit single-tenant configuration selects the same namespace as database access.
    set_current_tenant(None)
    monkeypatch.setenv("TENANT", "tenant-b")
    assert await reg.build_blocks("Agent") == {"identity": "<identity>\nprivate-tenant-b\n</identity>"}
    assert calls == ["tenant-a", "tenant-b"]

    # A signed identity cannot consume a warm entry belonging to the configured partition.
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("same-user"))
    with pytest.raises(RuntimeError, match="does not match the bound execution identity"):
        await reg.build_blocks("Agent")
    assert calls == ["tenant-a", "tenant-b"]


async def test_unbound_prompt_builds_never_share_an_implicit_cache_namespace(monkeypatch):
    from agentflow_core.config.settings import settings

    _disable_distributed_cache(monkeypatch)
    set_current_tenant(None)
    monkeypatch.setattr(settings, "AGENTFLOW_TENANT_ROUTING_MODE", "context")
    monkeypatch.setenv("TENANT", "configured-but-unbound")
    reg = _fresh_registry()
    calls = 0

    async def builder() -> str:
        nonlocal calls
        calls += 1
        return f"transient-{calls}"

    reg._register(PromptBlockRegistration(name="unbound", builder=builder, cache_scope="tenant"))
    assert await reg.build_blocks("Agent") == {"unbound": "<unbound>\ntransient-1\n</unbound>"}
    assert await reg.build_blocks("Agent") == {"unbound": "<unbound>\ntransient-2\n</unbound>"}
    assert reg._cache == {}


def test_invalidate_tenant_cache_drops_all_users_in_that_tenant():
    reg = _fresh_registry()
    # Two users in tenant A, plus an entry from tenant B that must survive.
    _seed(reg, "tenant-a:alice:MainAgent:available_skills")
    _seed(reg, "tenant-a:alice:MainAgent:available_artifacts")
    _seed(reg, "tenant-a:bob:MainAgent:available_skills")
    _seed(reg, "tenant-b:carol:MainAgent:available_skills")

    reg.invalidate_tenant_cache("tenant-a")

    assert _cache_key("tenant-a:alice:MainAgent:available_skills") not in reg._cache
    assert _cache_key("tenant-a:alice:MainAgent:available_artifacts") not in reg._cache
    assert _cache_key("tenant-a:bob:MainAgent:available_skills") not in reg._cache
    assert _cache_key("tenant-b:carol:MainAgent:available_skills") in reg._cache


def test_invalidate_tenant_cache_is_not_a_no_op_when_tenant_id_is_explicit():
    """Bugbot regression: the previous implementation read tenant_id from a
    contextvar that CRUD endpoints don't set, so the invalidation silently
    matched zero keys. Keep this test green to guarantee the helper keeps
    taking ``tenant_id`` as an explicit argument."""
    reg = _fresh_registry()
    _seed(reg, "acme:alice:MainAgent:available_skills")

    reg.invalidate_tenant_cache("acme")

    assert reg._cache == {}


def test_invalidate_tenant_cache_prefix_is_exact():
    """Tenant id must match exactly — a shorter tenant name must not
    accidentally evict entries from a longer-prefixed tenant."""
    reg = _fresh_registry()
    _seed(reg, "acme:alice:MainAgent:available_skills")
    _seed(reg, "acme-corp:alice:MainAgent:available_skills")

    reg.invalidate_tenant_cache("acme")

    # Structured tenant fields prevent "acme" from matching "acme-corp".
    assert _cache_key("acme:alice:MainAgent:available_skills") not in reg._cache
    assert _cache_key("acme-corp:alice:MainAgent:available_skills") in reg._cache


def test_invalidate_agent_cache_drops_only_target_agent_in_target_tenant():
    reg = _fresh_registry()
    _seed(reg, "tenant-a:alice:MainAgent:available_artifacts")
    _seed(reg, "tenant-a:bob:MainAgent:available_skills")
    _seed(reg, "tenant-a:alice:RecordsAgent:available_artifacts")
    _seed(reg, "tenant-a:alice:_:personalization")
    _seed(reg, "tenant-b:alice:MainAgent:available_artifacts")

    invalidated = reg.invalidate_agent_cache(tenant_id="tenant-a", agent_name="MainAgent")

    assert invalidated == 2
    assert _cache_key("tenant-a:alice:MainAgent:available_artifacts") not in reg._cache
    assert _cache_key("tenant-a:bob:MainAgent:available_skills") not in reg._cache
    assert _cache_key("tenant-a:alice:RecordsAgent:available_artifacts") in reg._cache
    assert _cache_key("tenant-a:alice:_:personalization") in reg._cache
    assert _cache_key("tenant-b:alice:MainAgent:available_artifacts") in reg._cache


def test_invalidate_user_cache_accepts_explicit_tenant_and_user():
    reg = _fresh_registry()
    _seed(reg, "tenant-a:alice:MainAgent:user_memory")
    _seed(reg, "tenant-a:alice:MainAgent:personalization")
    _seed(reg, "tenant-a:bob:MainAgent:user_memory")
    _seed(reg, "tenant-b:alice:MainAgent:user_memory")

    reg.invalidate_user_cache(tenant_id="tenant-a", user_id="alice")

    assert _cache_key("tenant-a:alice:MainAgent:user_memory") not in reg._cache
    assert _cache_key("tenant-a:alice:MainAgent:personalization") not in reg._cache
    assert _cache_key("tenant-a:bob:MainAgent:user_memory") in reg._cache
    assert _cache_key("tenant-b:alice:MainAgent:user_memory") in reg._cache


def test_invalidate_user_cache_prefix_is_exact():
    reg = _fresh_registry()
    _seed(reg, "tenant-a:user:MainAgent:user_memory")
    _seed(reg, "tenant-a:user-extra:MainAgent:user_memory")

    reg.invalidate_user_cache(tenant_id="tenant-a", user_id="user")

    assert _cache_key("tenant-a:user:MainAgent:user_memory") not in reg._cache
    assert _cache_key("tenant-a:user-extra:MainAgent:user_memory") in reg._cache


async def test_committed_resource_edit_waits_for_cross_worker_prompt_invalidation(monkeypatch: pytest.MonkeyPatch):
    from agentflow_core.agents.runtime_cache_invalidation import invalidate_runtime_caches_after_commit
    from agentflow_core.database.connection import tenant_context

    started = asyncio.Event()
    release = asyncio.Event()
    broadcast_task: asyncio.Task[None] | None = None
    bumped: list[str] = []

    expiring: list[str] = []

    class Transaction:
        def __init__(self) -> None:
            self.key = ""

        async def __aenter__(self) -> Transaction:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def incr(self, key: str) -> Transaction:
            self.key = key
            return self

        def expire(self, key: str, _ttl: int) -> Transaction:
            expiring.append(key)
            return self

        async def execute(self) -> list[object]:
            nonlocal broadcast_task
            broadcast_task = asyncio.current_task()
            started.set()
            await release.wait()
            bumped.append(self.key)
            return [2, True]

    class RedisBoundary:
        def pipeline(self, *, transaction: bool) -> Transaction:
            assert transaction, "INCR and EXPIRE must commit together"
            return Transaction()

    async def get_redis():
        return RedisBoundary()

    monkeypatch.setattr("agentflow_core.utils.redis_pool.get_shared_redis", get_redis)
    key = _cache_key("probe-tenant:probe-user:Agent:available_skills")
    prompt_block_registry._cache[key] = ("old disclosure", 0.0, 0.0)
    registry = SimpleNamespace(invalidate_cache=AsyncMock())
    async with tenant_context("probe-tenant"):
        operation = asyncio.create_task(
            invalidate_runtime_caches_after_commit(
                "agent-id",
                tools=False,
                operation="resource edit",
                tool_state=SimpleNamespace(),
                registry_factory=lambda: registry,
            )
        )
    try:
        await asyncio.wait_for(started.wait(), timeout=1.0)
        assert key not in prompt_block_registry._cache
        assert not operation.done(), "Save must not return before the other workers can observe invalidation"
    finally:
        release.set()
        await operation
        if broadcast_task is not None:
            await broadcast_task
        prompt_block_registry._cache.pop(key, None)
    assert bumped == expiring == ["agentflow:prompt_block_cache:tenant:probe-tenant"]
    registry.invalidate_cache.assert_awaited_once_with("agent-id")


def test_module_level_user_wrapper_threads_explicit_ids_through():
    key = _cache_key("probe-tenant:probe-user:Agent:block")
    prompt_block_registry._cache[key] = ("x", 0.0, 0.0)
    try:
        invalidate_user_prompt_block_cache(tenant_id="probe-tenant", user_id="probe-user")
        assert key not in prompt_block_registry._cache
    finally:
        prompt_block_registry._cache.pop(key, None)


async def test_build_blocks_without_redis_serves_local_cache_and_warns(monkeypatch: pytest.MonkeyPatch):
    import agentflow_core.prompts.block_registry as block_registry_module

    _disable_distributed_cache(monkeypatch)
    warnings: list[dict[str, object]] = []
    monkeypatch.setattr(
        block_registry_module.logger,
        "warning",
        lambda message, **kwargs: warnings.append({"message": message, **kwargs}),
    )
    reg = _fresh_registry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))

    async def builder() -> str:
        raise AssertionError("the local entry should be served")

    reg._register(PromptBlockRegistration(name="local", agents=["Agent"], builder=builder, ttl=300))
    now = time.monotonic()
    reg._cache[_cache_key("tenant-a:user-1:Agent:local")] = ("<local>\nlocal-cached\n</local>", now, now)

    assert await reg.build_blocks("Agent") == {"local": "<local>\nlocal-cached\n</local>"}
    assert [(w["event"], w["data"]) for w in warnings] == [
        ("prompt_block.cache.local_only", {"reason": "redis_unavailable", "operation": "lookup"})
    ]


async def test_build_blocks_preserves_registration_order_across_cached_and_built_results(
    monkeypatch: pytest.MonkeyPatch,
):
    _disable_distributed_cache(monkeypatch)
    reg = _fresh_registry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))

    async def first_builder() -> str:
        return "first-built"

    async def second_builder() -> str:
        raise AssertionError("second block should be served from cache")

    async def third_builder() -> str:
        return "third-built"

    reg._register(PromptBlockRegistration(name="first", agents=["Agent"], builder=first_builder, ttl=300))
    reg._register(PromptBlockRegistration(name="second", agents=["Agent"], builder=second_builder, ttl=300))
    reg._register(PromptBlockRegistration(name="third", agents=["Agent"], builder=third_builder, ttl=300))
    now = time.monotonic()
    reg._cache[_cache_key("tenant-a:user-1:Agent:second")] = ("<second>\nsecond-cached\n</second>", now, now)

    result = await reg.build_blocks("Agent")

    assert list(result) == ["first", "second", "third"]
    assert result == {
        "first": "<first>\nfirst-built\n</first>",
        "second": "<second>\nsecond-cached\n</second>",
        "third": "<third>\nthird-built\n</third>",
    }


async def test_expired_prompt_block_serves_stale_and_refreshes_in_background(monkeypatch: pytest.MonkeyPatch):
    _disable_distributed_cache(monkeypatch)
    reg = _fresh_registry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))
    refresh_started = asyncio.Event()
    allow_refresh = asyncio.Event()
    calls = 0

    async def slow_builder() -> str:
        nonlocal calls
        calls += 1
        refresh_started.set()
        await allow_refresh.wait()
        return "fresh"

    reg._register(PromptBlockRegistration(name="slow", agents=["Agent"], builder=slow_builder, ttl=1))
    stale_ts = time.monotonic() - 1
    key = _cache_key("tenant-a:user-1:Agent:slow")
    reg._cache[key] = ("<slow>\nstale\n</slow>", stale_ts, stale_ts)

    result = await asyncio.wait_for(reg.build_blocks("Agent"), timeout=0.1)

    assert result == {"slow": "<slow>\nstale\n</slow>"}
    await asyncio.wait_for(refresh_started.wait(), timeout=1)
    assert calls == 1
    assert len(reg._refresh_tasks) == 1
    allow_refresh.set()

    async def _wait_for_refreshed_cache() -> None:
        while reg._cache[key][0] != "<slow>\nfresh\n</slow>" or reg._refresh_tasks:
            await asyncio.sleep(0)

    await asyncio.wait_for(_wait_for_refreshed_cache(), timeout=1)


async def test_explicit_prompt_block_invalidation_cancels_inflight_stale_refresh(monkeypatch: pytest.MonkeyPatch):
    _disable_distributed_cache(monkeypatch)
    reg = _fresh_registry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))
    refresh_started = asyncio.Event()
    allow_refresh = asyncio.Event()
    calls = 0

    async def slow_builder() -> str:
        nonlocal calls
        calls += 1
        refresh_started.set()
        await allow_refresh.wait()
        return "fresh"

    reg._register(PromptBlockRegistration(name="slow", agents=["Agent"], builder=slow_builder, ttl=1))
    stale_ts = time.monotonic() - 1
    key = _cache_key("tenant-a:user-1:Agent:slow")
    reg._cache[key] = ("<slow>\nstale\n</slow>", stale_ts, stale_ts)

    assert await asyncio.wait_for(reg.build_blocks("Agent"), timeout=0.1) == {"slow": "<slow>\nstale\n</slow>"}
    await asyncio.wait_for(refresh_started.wait(), timeout=1)
    refresh_task = reg._refresh_tasks[key]

    reg.invalidate_block_cache("slow", tenant_id="tenant-a")

    async def _wait_for_cancelled_refresh() -> None:
        while not refresh_task.done():
            await asyncio.sleep(0)

    await asyncio.wait_for(_wait_for_cancelled_refresh(), timeout=1)
    assert refresh_task.cancelled()
    assert key not in reg._refresh_tasks
    assert key not in reg._cache

    allow_refresh.set()
    result = await asyncio.wait_for(reg.build_blocks("Agent"), timeout=1)

    assert result == {"slow": "<slow>\nfresh\n</slow>"}
    assert calls == 2


async def test_explicit_prompt_block_invalidation_does_not_serve_stale(monkeypatch: pytest.MonkeyPatch):
    _disable_distributed_cache(monkeypatch)
    reg = _fresh_registry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))
    calls = 0

    async def builder() -> str:
        nonlocal calls
        calls += 1
        return "fresh"

    reg._register(PromptBlockRegistration(name="slow", agents=["Agent"], builder=builder, ttl=1))
    stale_ts = time.monotonic() - 1
    key = _cache_key("tenant-a:user-1:Agent:slow")
    reg._cache[key] = ("<slow>\nstale\n</slow>", stale_ts, stale_ts)

    reg.invalidate_block_cache("slow", tenant_id="tenant-a")
    result = await reg.build_blocks("Agent")

    assert result == {"slow": "<slow>\nfresh\n</slow>"}
    assert calls == 1
    assert reg._cache[key][0] == "<slow>\nfresh\n</slow>"


async def test_skip_prompt_block_cache_signal_returns_content_without_writing_cache():
    reg = _fresh_registry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))
    calls = 0

    async def transient_builder() -> str:
        nonlocal calls
        calls += 1
        raise SkipPromptBlockCache("degraded content", reason="transient dependency")

    reg._register(PromptBlockRegistration(name="transient", agents=["Agent"], builder=transient_builder, ttl=300))

    first = await reg.build_blocks("Agent")
    second = await reg.build_blocks("Agent")

    assert first == {"transient": "<transient>\ndegraded content\n</transient>"}
    assert second == {"transient": "<transient>\ndegraded content\n</transient>"}
    assert calls == 2
    assert _cache_key("tenant-a:user-1:Agent:transient") not in reg._cache

    with pytest.raises(PromptBlockContractError, match="transient.*temporarily unavailable"):
        await reg.build_blocks("Agent", raise_on_error=True)
    assert _cache_key("tenant-a:user-1:Agent:transient") not in reg._cache


async def test_real_time_blocks_are_not_cached():
    reg = _fresh_registry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))
    calls = 0

    async def realtime_builder() -> str:
        nonlocal calls
        calls += 1
        return f"value-{calls}"

    reg._register(
        PromptBlockRegistration(
            name="turn_context",
            agents=["Agent"],
            builder=realtime_builder,
            scope="turn",
        )
    )

    first = await reg.build_blocks("Agent")
    second = await reg.build_blocks("Agent")

    assert first == {"turn_context": "<turn_context>\nvalue-1\n</turn_context>"}
    assert second == {"turn_context": "<turn_context>\nvalue-2\n</turn_context>"}
    assert _cache_key("tenant-a:user-1:Agent:turn_context") not in reg._cache


def test_invalidate_block_cache_drops_only_named_block():
    reg = _fresh_registry()
    _seed(reg, "tenant-a:alice:MainAgent:crm_context")
    _seed(reg, "tenant-a:bob:MainAgent:crm_context")
    _seed(reg, "tenant-a:alice:MainAgent:tasks_overview")
    _seed(reg, "tenant-b:alice:MainAgent:crm_context")

    evicted = reg.invalidate_block_cache("crm_context", tenant_id="tenant-a")

    assert evicted == 2
    assert _cache_key("tenant-a:alice:MainAgent:crm_context") not in reg._cache
    assert _cache_key("tenant-a:bob:MainAgent:crm_context") not in reg._cache
    assert _cache_key("tenant-a:alice:MainAgent:tasks_overview") in reg._cache
    assert _cache_key("tenant-b:alice:MainAgent:crm_context") in reg._cache


def _record_generation_bumps(monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], asyncio.Event]:
    """Fake shared Redis that records each generation key the registry bumps."""
    bumped: list[str] = []
    committed = asyncio.Event()

    class Transaction:
        async def __aenter__(self) -> Transaction:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def incr(self, key: str) -> Transaction:
            bumped.append(key)
            return self

        def expire(self, _key: str, _ttl: int) -> Transaction:
            return self

        async def execute(self) -> list[object]:
            committed.set()
            return [1, True]

    class RedisBoundary:
        def pipeline(self, *, transaction: bool) -> Transaction:
            assert transaction, "INCR and EXPIRE must commit together"
            return Transaction()

    async def get_redis() -> RedisBoundary:
        return RedisBoundary()

    monkeypatch.setattr("agentflow_core.utils.redis_pool.get_shared_redis", get_redis)
    return bumped, committed


async def test_invalidate_block_cache_bumps_tenant_block_generation(monkeypatch):
    bumped, committed = _record_generation_bumps(monkeypatch)
    reg = _fresh_registry()

    reg.invalidate_block_cache("crm_context", tenant_id="tenant-a")

    await asyncio.wait_for(committed.wait(), timeout=1.0)
    assert bumped == ["agentflow:prompt_block_cache:block:tenant-a:crm_context"]


async def test_invalidate_block_cache_without_tenant_bumps_global_block_generation(monkeypatch):
    bumped, committed = _record_generation_bumps(monkeypatch)
    reg = _fresh_registry()

    reg.invalidate_block_cache("crm_context")

    await asyncio.wait_for(committed.wait(), timeout=1.0)
    assert bumped == ["agentflow:prompt_block_cache:block_global:crm_context"]


async def test_distributed_cache_keys_preserve_structured_fields(monkeypatch):
    class _Redis:
        async def mget(self, keys: list[str]) -> list[object]:
            assert keys == [
                "agentflow:prompt_block_cache:tenant:tenant:a",
                f"agentflow:prompt_block_cache:user:tenant:a:{canonical_test_user_id('auth0|user:1')}",
                "agentflow:prompt_block_cache:block:tenant:a:crm_context",
                "agentflow:prompt_block_cache:block_global:crm_context",
            ]
            return [b"1", "2", None, 4]

    async def _get_shared_redis() -> _Redis:
        return _Redis()

    monkeypatch.setattr("agentflow_core.utils.redis_pool.get_shared_redis", _get_shared_redis)

    key = PromptBlockCacheKey(
        tenant_id="tenant:a",
        user_id=canonical_test_user_id("auth0|user:1"),
        agent_name="Agent",
        block_name="crm_context",
        scope_key="kb:scope",
    )

    distributed = (await PromptBlockRegistry._distributed_cache_keys({"crm_context": key}))["crm_context"]

    assert distributed.tenant_id == "tenant:a"
    assert distributed.user_id == canonical_test_user_id("auth0|user:1")
    assert distributed.agent_name == "Agent"
    assert distributed.block_name == "crm_context"
    assert distributed.scope_key == "kb:scope|distributed=v1.2.0.4"


async def test_multi_section_block_is_wrapped_with_canonical_block_tag():
    reg = _fresh_registry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))

    async def memory_builder() -> str:
        return "<user_memory>\nUser facts\n</user_memory>\n<agent_memory>\nAgent facts\n</agent_memory>"

    reg._register(PromptBlockRegistration(name="user_memory", agents=["Agent"], builder=memory_builder, ttl=300))

    result = await reg.build_blocks("Agent")

    assert result == {
        "user_memory": (
            "<user_memory>\n"
            "<user_memory>\n"
            "User facts\n"
            "</user_memory>\n"
            "<agent_memory>\n"
            "Agent facts\n"
            "</agent_memory>\n"
            "</user_memory>"
        ),
    }


async def test_shared_agent_cache_scope_reuses_cached_build_across_agents(monkeypatch: pytest.MonkeyPatch):
    _disable_distributed_cache(monkeypatch)
    reg = _fresh_registry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))
    calls = 0

    async def builder() -> str:
        nonlocal calls
        calls += 1
        return f"value-{calls}"

    reg._register(
        PromptBlockRegistration(
            name="shared_context",
            agents=["Agent", "OtherAgent"],
            builder=builder,
            ttl=300,
            agent_cache_scope="shared",
        )
    )

    first = await reg.build_blocks("Agent")
    second = await reg.build_blocks("OtherAgent")

    assert first == {"shared_context": "<shared_context>\nvalue-1\n</shared_context>"}
    assert second == {"shared_context": "<shared_context>\nvalue-1\n</shared_context>"}
    assert calls == 1
    assert _cache_key("tenant-a:user-1:_:shared_context") in reg._cache
    assert _cache_key("tenant-a:user-1:Agent:shared_context") not in reg._cache
    assert _cache_key("tenant-a:user-1:OtherAgent:shared_context") not in reg._cache


async def test_default_agent_cache_scope_stays_agent_specific(monkeypatch: pytest.MonkeyPatch):
    _disable_distributed_cache(monkeypatch)
    reg = _fresh_registry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))
    calls = 0

    async def builder() -> str:
        nonlocal calls
        calls += 1
        return f"value-{calls}"

    reg._register(
        PromptBlockRegistration(
            name="agent_context",
            agents=["Agent", "OtherAgent"],
            builder=builder,
            ttl=300,
        )
    )

    first = await reg.build_blocks("Agent")
    second = await reg.build_blocks("OtherAgent")

    assert first == {"agent_context": "<agent_context>\nvalue-1\n</agent_context>"}
    assert second == {"agent_context": "<agent_context>\nvalue-2\n</agent_context>"}
    assert calls == 2
    assert _cache_key("tenant-a:user-1:Agent:agent_context") in reg._cache
    assert _cache_key("tenant-a:user-1:OtherAgent:agent_context") in reg._cache


async def test_metadata_overrides_control_dynamic_cache_and_targeting():
    reg = _fresh_registry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))
    calls = 0

    async def builder() -> str:
        nonlocal calls
        calls += 1
        return f"value-{calls}"

    reg._register(PromptBlockRegistration(name="shared_context", agents=["OtherAgent"], builder=builder, ttl=300))

    overrides = {
        "shared_context": prompt_block_row("shared_context", type="dynamic", agents=["Agent"], mode="real_time")
    }
    first = await reg.build_blocks("Agent", metadata_overrides=overrides)
    second = await reg.build_blocks("Agent", metadata_overrides=overrides)

    assert first == {"shared_context": "<shared_context>\nvalue-1\n</shared_context>"}
    assert second == {"shared_context": "<shared_context>\nvalue-2\n</shared_context>"}
    assert _cache_key("tenant-a:user-1:Agent:shared_context") not in reg._cache


async def test_build_blocks_orders_cached_and_built_blocks_by_metadata_overrides(
    monkeypatch: pytest.MonkeyPatch,
):
    _disable_distributed_cache(monkeypatch)
    reg = _fresh_registry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))

    async def cached_builder() -> str:
        raise AssertionError("cached block should not rebuild")

    async def built_builder() -> str:
        return "built"

    reg._register(PromptBlockRegistration(name="cached_context", agents=["Agent"], builder=cached_builder, ttl=300))
    reg._register(PromptBlockRegistration(name="built_context", agents=["Agent"], builder=built_builder, ttl=300))
    now = time.monotonic()
    reg._cache[_cache_key("tenant-a:user-1:Agent:cached_context")] = (
        "<cached_context>\ncached\n</cached_context>",
        now,
        now,
    )

    result = await reg.build_blocks(
        "Agent",
        metadata_overrides={
            "cached_context": prompt_block_row("cached_context", type="dynamic", order=20),
            "built_context": prompt_block_row("built_context", type="dynamic", order=10),
        },
    )

    assert list(result) == ["built_context", "cached_context"]
    assert result == {
        "built_context": "<built_context>\nbuilt\n</built_context>",
        "cached_context": "<cached_context>\ncached\n</cached_context>",
    }


async def test_build_blocks_can_raise_builder_errors_for_status_callers():
    reg = _fresh_registry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))

    async def failing_builder() -> str:
        raise RuntimeError("dependency unavailable")

    reg._register(PromptBlockRegistration(name="failing", agents=["Agent"], builder=failing_builder, ttl=300))

    assert await reg.build_blocks("Agent") == {}
    with pytest.raises(RuntimeError, match="dependency unavailable"):
        await reg.build_blocks("Agent", raise_on_error=True)


def test_oversized_eviction_is_per_tenant_fair_share():
    """A noisy tenant's cache growth must not evict another tenant's hot entries.

    Prior behavior sorted the entire cache by last-access and evicted the
    bottom 20%, which let one tenant push every other tenant's entries out.
    The new behavior computes a per-tenant fair share and evicts within the
    offender only — under-share tenants are never touched.
    """
    reg = _fresh_registry()
    reg.MAX_CACHE_SIZE = 10

    # Quiet tenant with 2 hot entries. Use the smallest (oldest) timestamps
    # so that, under the old global-LRU policy, these would be evicted first.
    reg._cache[_cache_key("quiet:u:A:block_old_1")] = ("v", 0.0, 1.0)
    reg._cache[_cache_key("quiet:u:A:block_old_2")] = ("v", 0.0, 2.0)

    # Noisy tenant with 20 entries, all with larger timestamps than the
    # quiet tenant's entries.
    for i in range(20):
        reg._cache[_cache_key(f"noisy:u:A:block_{i}")] = ("v", 0.0, float(100 + i))

    reg._evict_if_oversized()

    # Quiet tenant's entries must survive even though they are globally
    # oldest — they're within the quiet tenant's fair share.
    assert _cache_key("quiet:u:A:block_old_1") in reg._cache
    assert _cache_key("quiet:u:A:block_old_2") in reg._cache

    # Noisy tenant must be trimmed. With MAX_CACHE_SIZE=10 and 2 tenants,
    # fair share = 5; excess = 15. The 15 oldest noisy entries (indices 0-14)
    # must be gone, and the 5 newest (indices 15-19) must remain.
    for i in range(15):
        assert _cache_key(f"noisy:u:A:block_{i}") not in reg._cache, f"noisy block_{i} should have been evicted"
    for i in range(15, 20):
        assert _cache_key(f"noisy:u:A:block_{i}") in reg._cache, f"noisy block_{i} should have survived"


def test_oversized_eviction_bounds_cache_when_tenants_outnumber_cap():
    """More distinct tenants than ``MAX_CACHE_SIZE`` ⇒ fair-share=1 floor
    prevents any per-tenant eviction, so cache must still shrink via a
    global LRU fallback. Without it the cache grows without bound as new
    tenants arrive.
    """
    reg = _fresh_registry()
    reg.MAX_CACHE_SIZE = 5

    # 10 tenants, one entry each — each tenant is already at the fair_share
    # floor of 1, so per-tenant eviction leaves every entry in place.
    # The global LRU overflow pass must drop 5 oldest to bring cache to cap.
    for i in range(10):
        reg._cache[_cache_key(f"tenant_{i}:u:A:block")] = ("v", 0.0, float(i))

    reg._evict_if_oversized()

    # Exactly MAX_CACHE_SIZE entries remain.
    assert len(reg._cache) == reg.MAX_CACHE_SIZE, (
        f"expected cache bounded at {reg.MAX_CACHE_SIZE}, got {len(reg._cache)}"
    )
    # The 5 oldest tenants (0-4) were evicted; the 5 newest (5-9) survive.
    for i in range(5):
        assert _cache_key(f"tenant_{i}:u:A:block") not in reg._cache, f"tenant_{i} should have been evicted"
    for i in range(5, 10):
        assert _cache_key(f"tenant_{i}:u:A:block") in reg._cache, f"tenant_{i} should have survived"


async def test_prompt_block_cannot_serve_stale_beyond_one_additional_ttl(monkeypatch):
    _disable_distributed_cache(monkeypatch)
    reg = _fresh_registry()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-a", user_id=canonical_test_user_id("user-1"))

    async def builder():
        return "fresh"

    reg._register(PromptBlockRegistration(name="bounded", agents=["Agent"], builder=builder, ttl=1))
    key = _cache_key("tenant-a:user-1:Agent:bounded")
    old = time.monotonic() - 3
    reg._cache[key] = ("<bounded>\nstale\n</bounded>", old, old)
    assert await reg.build_blocks("Agent") == {"bounded": "<bounded>\nfresh\n</bounded>"}
    assert reg._refresh_tasks == {}


async def test_background_prompt_refresh_has_deadline_and_releases_its_task(monkeypatch):
    import agentflow_core.prompts.block_registry as module

    reg = _fresh_registry()
    monkeypatch.setattr(module, "PROMPT_BLOCK_BUILDER_TIMEOUT_SECONDS", 0)

    async def blocked_builder():
        await asyncio.Event().wait()

    registration = PromptBlockRegistration(name="blocked", agents=["Agent"], builder=blocked_builder, ttl=1)
    key = _cache_key("tenant-a:user-1:Agent:blocked")
    reg._schedule_cache_refresh(cache_key=key, reg=registration, agent_name="Agent", user_timezone=None)
    task = reg._refresh_tasks[key]
    await asyncio.wait_for(task, timeout=1)
    assert reg._refresh_tasks == {}
    assert key not in reg._cache
