"""The host<->sandbox channel contract (SEC-6, roadmap C31), run against every runtime that can ship.

Each case starts a real worker whose user code misbehaves and asserts only what the host sees: frames come from the
runtime, never from user output; every byte the host buffers is bounded; a flood cannot hold up a result; and the
runtime's limits stop a runaway without taking the host down. ``tests/fixtures/sandbox_channel_runtimes.py`` lists
the runtimes.
"""

from __future__ import annotations

from collections.abc import Iterator
import time

import pytest

from framework.tools.sandbox.channel import (
    ChannelLimits,
    SandboxWorkerOutputLimitError,
    SandboxWorkerTimeoutError,
)
from tests.fixtures.sandbox_channel_runtimes import (
    OVERSIZED_RESULT_BYTES,
    SANDBOX_CHANNEL_RUNTIMES,
    Behaviour,
    ContractWorker,
    SandboxChannelRuntime,
)

_CALL_TIMEOUT_SECONDS = 30.0
_EXIT_TIMEOUT_SECONDS = 10.0
_EXIT_POLL_SECONDS = 0.01
_LIMITS = ChannelLimits(max_frame_bytes=OVERSIZED_RESULT_BYTES // 2, diagnostic_tail_bytes=4096)


@pytest.fixture(params=SANDBOX_CHANNEL_RUNTIMES, ids=lambda runtime: runtime.name)
def runtime(request: pytest.FixtureRequest) -> SandboxChannelRuntime:
    candidate: SandboxChannelRuntime = request.param
    if not candidate.available():
        pytest.skip(f"Requires the CI-provisioned {candidate.name} sandbox runtime")
    return candidate


@pytest.fixture
def start(runtime: SandboxChannelRuntime) -> Iterator[object]:
    workers: list[ContractWorker] = []

    def _start(behaviour: Behaviour) -> ContractWorker:
        worker = runtime.start(behaviour, _LIMITS)
        workers.append(worker)
        return worker

    yield _start
    for worker in workers:
        worker.close()


@pytest.mark.protected_behavior("sandbox-channel-user-output-cannot-forge-frames")
def test_user_output_cannot_forge_rpc_frames(start) -> None:
    worker = start(Behaviour.FORGE_FRAMES)

    assert worker.call(timeout=_CALL_TIMEOUT_SECONDS) == {"genuine": True, "frameChannelWritable": False}
    assert worker.call(timeout=_CALL_TIMEOUT_SECONDS) == {"genuine": True, "frameChannelWritable": False}
    assert worker.is_running()


@pytest.mark.protected_behavior("sandbox-channel-oversized-frame-raises-output-limit-and-kills-worker")
def test_a_frame_past_the_cap_raises_the_typed_error_and_kills_the_worker(start) -> None:
    worker = start(Behaviour.OVERSIZED_RESULT)

    with pytest.raises(SandboxWorkerOutputLimitError, match="output limit"):
        worker.call(timeout=_CALL_TIMEOUT_SECONDS)

    assert not worker.is_running()


@pytest.mark.protected_behavior("sandbox-channel-stdout-flood-is-bounded-and-cannot-block-a-result")
def test_a_stdout_flood_without_newlines_is_bounded_and_cannot_block_a_result(start) -> None:
    worker = start(Behaviour.FLOOD_STDOUT_WITHOUT_NEWLINE)

    assert worker.call(timeout=_CALL_TIMEOUT_SECONDS) == {"genuine": True}
    assert worker.call(timeout=_CALL_TIMEOUT_SECONDS) == {"genuine": True}
    assert len(worker.diagnostics().encode()) <= _LIMITS.diagnostic_tail_bytes


@pytest.mark.protected_behavior("sandbox-channel-stderr-flood-cannot-block-a-result")
def test_a_stderr_flood_cannot_block_a_result(start) -> None:
    worker = start(Behaviour.FLOOD_STDERR)

    assert worker.call(timeout=_CALL_TIMEOUT_SECONDS) == {"genuine": True}
    assert worker.call(timeout=_CALL_TIMEOUT_SECONDS) == {"genuine": True}
    assert len(worker.diagnostics().encode()) <= _LIMITS.diagnostic_tail_bytes


@pytest.mark.protected_behavior("sandbox-channel-runaway-cpu-is-killed-at-the-deadline")
def test_runaway_cpu_is_killed_at_the_call_deadline(start) -> None:
    worker = start(Behaviour.SPIN_CPU)

    with pytest.raises(SandboxWorkerTimeoutError, match="timed out after 2"):
        worker.call(timeout=2.0)

    assert not worker.is_running()


@pytest.mark.protected_behavior("sandbox-channel-memory-exhaustion-ends-the-worker-not-the-host")
def test_memory_exhaustion_ends_the_worker_and_not_the_host(start) -> None:
    worker = start(Behaviour.EXHAUST_MEMORY)

    with pytest.raises(RuntimeError, match="closed its frame channel"):
        worker.call(timeout=_CALL_TIMEOUT_SECONDS)

    # The channel reaches EOF as the dying runtime closes stdout, a moment before the process is reaped.
    assert _exits_within(worker, seconds=_EXIT_TIMEOUT_SECONDS)
    assert start(Behaviour.FLOOD_STDERR).call(timeout=_CALL_TIMEOUT_SECONDS) == {"genuine": True}


def _exits_within(worker: ContractWorker, *, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while worker.is_running():
        if time.monotonic() >= deadline:
            return False
        time.sleep(_EXIT_POLL_SECONDS)
    return True
