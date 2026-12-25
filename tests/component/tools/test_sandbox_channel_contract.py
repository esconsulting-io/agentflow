"""The host<->sandbox channel contract (SEC-6, roadmap C31) on the SugarBun runtime.

Each case runs misbehaving user code through the production ``SugarbunWorkerPool`` and asserts only what the host
sees: results come from the runtime, never from user output; output the host keeps is bounded; a flood cannot hold up
a result; and a runaway is stopped by the runtime's limits, its worker retired, without taking the host down.
``tests/fixtures/sandbox_channel_runtimes.py`` holds the user code.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable

import pytest

from agentflow_core.tools.sandbox.sugarbun_pool import SugarbunToolLimitError, SugarbunToolTimeout, SugarbunWorkerPool
from tests.fixtures.prerequisites import sugarbun_runtime  # noqa: F401 - pytest fixture
from tests.fixtures.sandbox_channel_runtimes import (
    CONTRACT_POOL_LIMITS,
    Behaviour,
    ContractCase,
    contract_bundle,
)

pytestmark = pytest.mark.usefixtures("sugarbun_runtime")

_CALL_TIMEOUT_SECONDS = 30.0


@pytest.fixture
async def start() -> AsyncIterator[Callable[[Behaviour], ContractCase]]:
    pools: list[SugarbunWorkerPool] = []

    def _start(behaviour: Behaviour) -> ContractCase:
        pool = SugarbunWorkerPool(CONTRACT_POOL_LIMITS)
        pools.append(pool)
        return ContractCase(pool=pool, bundle=contract_bundle(behaviour))

    yield _start
    for pool in pools:
        await pool.shutdown()


@pytest.mark.protected_behavior("sandbox-channel-user-output-cannot-forge-frames")
async def test_user_output_cannot_forge_rpc_frames(start) -> None:
    case = start(Behaviour.FORGE_FRAMES)
    host_calls: list[str] = []

    async def host_call(name, payload):
        host_calls.append(name)
        return {}

    expected = {"genuine": True, "frameChannelWritable": False}
    assert await case.call(time_limit=_CALL_TIMEOUT_SECONDS, host_call=host_call) == expected
    assert await case.call(time_limit=_CALL_TIMEOUT_SECONDS, host_call=host_call) == expected
    assert host_calls == []
    assert case.live_workers == 1


@pytest.mark.protected_behavior("sandbox-channel-oversized-frame-raises-output-limit-and-kills-worker")
async def test_a_frame_past_the_cap_raises_the_typed_error_and_kills_the_worker(start) -> None:
    case = start(Behaviour.OVERSIZED_RESULT)

    with pytest.raises(SugarbunToolLimitError, match="over the 1048576-byte cap"):
        await case.call(time_limit=_CALL_TIMEOUT_SECONDS)

    assert case.live_workers == 0


@pytest.mark.protected_behavior("sandbox-channel-stdout-flood-is-bounded-and-cannot-block-a-result")
async def test_a_stdout_flood_without_newlines_is_bounded_and_cannot_block_a_result(start) -> None:
    case = start(Behaviour.FLOOD_STDOUT_WITHOUT_NEWLINE)

    assert await case.call(time_limit=_CALL_TIMEOUT_SECONDS) == {"genuine": True}
    assert await case.call(time_limit=_CALL_TIMEOUT_SECONDS) == {"genuine": True}
    assert case.live_workers == 1


@pytest.mark.protected_behavior("sandbox-channel-stderr-flood-cannot-block-a-result")
async def test_a_stderr_flood_cannot_block_a_result(start) -> None:
    case = start(Behaviour.FLOOD_STDERR)

    assert await case.call(time_limit=_CALL_TIMEOUT_SECONDS) == {"genuine": True}
    assert await case.call(time_limit=_CALL_TIMEOUT_SECONDS) == {"genuine": True}
    assert case.live_workers == 1


@pytest.mark.protected_behavior("sandbox-channel-runaway-cpu-is-killed-at-the-deadline")
async def test_runaway_cpu_is_killed_at_the_call_deadline(start) -> None:
    case = start(Behaviour.SPIN_CPU)

    with pytest.raises(SugarbunToolTimeout):
        await case.call(time_limit=2.0)

    assert case.live_workers == 0


@pytest.mark.protected_behavior("sandbox-channel-memory-exhaustion-ends-the-worker-not-the-host")
async def test_memory_exhaustion_ends_the_worker_and_not_the_host(start) -> None:
    case = start(Behaviour.EXHAUST_MEMORY)

    with pytest.raises(SugarbunToolLimitError, match="memory limit"):
        await case.call(time_limit=_CALL_TIMEOUT_SECONDS)

    assert case.live_workers == 0
    assert await start(Behaviour.FLOOD_STDERR).call(time_limit=_CALL_TIMEOUT_SECONDS) == {"genuine": True}


@pytest.mark.protected_behavior("sandbox-channel-worker-runs-under-resource-limits")
async def test_the_worker_runs_under_its_resource_limits() -> None:
    pool = SugarbunWorkerPool(CONTRACT_POOL_LIMITS)
    try:
        worker = await pool._spawn_worker(CONTRACT_POOL_LIMITS)
        try:
            # SugarBun caps the worker's memory with a delegated cgroup or, without one, a parent-side watchdog.
            assert worker.memory_limit in {"cgroup", "watchdog"}
        finally:
            await worker.kill()
    finally:
        await pool.shutdown()
