"""Concurrent authorization observations cannot restore revoked turn snapshots."""

import asyncio

from agentflow_core.execution.mcp_runtime_cache import McpRuntimeCache


async def test_later_authorization_observation_fences_an_inflight_snapshot_and_inherited_guards():
    cache = McpRuntimeCache()
    scope = ("tenant", "member", "child", "root")
    key = (*scope, "server")
    cache.observe_authorization(scope, "grant-1", authority_agent_id="parent")
    started, release = asyncio.Event(), asyncio.Event()

    async def old_read():
        started.set()
        await release.wait()
        return None

    borrower = asyncio.create_task(cache.resolve(cache.credentials, key, old_read))
    await started.wait()
    cache.observe_authorization(scope, "revoked", authority_agent_id="parent")
    release.set()
    await borrower
    # The old operation was authorized before revocation, but cannot poison the next dispatch's snapshot.
    assert key not in cache.credentials

    async def current_read():
        return None

    cache.observe_authorization(scope, "child-assignment", authority_agent_id="child")
    await cache.resolve(cache.credentials, key, current_read)
    # Inherited native tools have a parent assignment guard and a child resource guard. Alternating those
    # unchanged observations must retain the same shared snapshot, rather than reload credentials every call.
    cache.observe_authorization(scope, "revoked", authority_agent_id="parent")
    cache.observe_authorization(scope, "child-assignment", authority_agent_id="child")

    async def unexpected_reload():
        raise AssertionError("Unchanged inherited guards discarded the shared snapshot")

    assert await cache.resolve(cache.credentials, key, unexpected_reload) is None
