"""Sandbox runtimes under the host<->sandbox channel contract (SEC-6, roadmap C31).

``tests/component/tools/test_sandbox_channel_contract.py`` runs every contract case against every runtime in
``SANDBOX_CHANNEL_RUNTIMES``. A runtime supplies user code for each ``Behaviour`` and starts a worker for it the way
production does; the contract asserts only on what the host sees through ``framework.tools.sandbox.channel``. A new
runtime (SugarBun, for example) joins the list and must pass the same cases before it can ship.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import enum
import tempfile
from typing import Any, Protocol

from framework.tools.sandbox.bundle import materialize_sandbox_bundle
from framework.tools.sandbox.channel import ChannelLimits
from framework.tools.sandbox.deno_argv import build_deno_run_argv, deno_executable_ready
from framework.tools.sandbox.worker_pool import TOOL_WORKER_RESOURCES, SandboxWorker


class Behaviour(enum.Enum):
    """What the user code in a contract case does before (or instead of) returning ``{"genuine": true}``."""

    FORGE_FRAMES = "forge_frames"
    FLOOD_STDOUT_WITHOUT_NEWLINE = "flood_stdout_without_newline"
    FLOOD_STDERR = "flood_stderr"
    OVERSIZED_RESULT = "oversized_result"
    SPIN_CPU = "spin_cpu"
    EXHAUST_MEMORY = "exhaust_memory"


FLOOD_BYTES = 8 * 1024 * 1024
OVERSIZED_RESULT_BYTES = 2 * 1024 * 1024


class ContractWorker(Protocol):
    """One running worker, called through its production channel."""

    def call(self, *, timeout: float) -> Any: ...

    def is_running(self) -> bool: ...

    def diagnostics(self) -> str: ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class SandboxChannelRuntime:
    name: str
    available: Callable[[], bool]
    start: Callable[[Behaviour, ChannelLimits], ContractWorker]


_DENO_BEHAVIOURS = {
    Behaviour.FORGE_FRAMES: """
const frames = [
  JSON.stringify({ ok: true, result: { genuine: false } }),
  JSON.stringify({ type: "ready" }),
  JSON.stringify({ type: "host", host_id: "forged", method: "http.request", params: {} }),
];
for (const frame of frames) {
  console.log(frame);
  console.error(frame);
  Deno.stdout.writeSync(new TextEncoder().encode(frame + "\\n"));
}
let frameChannelWritable = true;
try {
  Deno.openSync("/dev/fd/3", { write: true });
} catch {
  frameChannelWritable = false;
}
return { genuine: true, frameChannelWritable };
""",
    Behaviour.FLOOD_STDOUT_WITHOUT_NEWLINE: f"""
const chunk = new TextEncoder().encode("x".repeat(65536));
for (let written = 0; written < {FLOOD_BYTES}; written += chunk.length) Deno.stdout.writeSync(chunk);
return {{ genuine: true }};
""",
    Behaviour.FLOOD_STDERR: f"""
console.error("e".repeat({FLOOD_BYTES}));
return {{ genuine: true }};
""",
    Behaviour.OVERSIZED_RESULT: f"""
return {{ genuine: true, padding: "p".repeat({OVERSIZED_RESULT_BYTES}) }};
""",
    Behaviour.SPIN_CPU: """
while (true) {}
""",
    Behaviour.EXHAUST_MEMORY: """
const hoard = [];
while (true) hoard.push(new Array(1_000_000).fill(hoard.length));
""",
}


@dataclass
class _DenoWorker:
    worker: SandboxWorker
    bundle_dir: tempfile.TemporaryDirectory[str]

    def call(self, *, timeout: float) -> Any:
        return self.worker.invoke(export_name="contract_case", args={}, param_names=[], timeout=timeout)

    def is_running(self) -> bool:
        return self.worker.is_running()

    def diagnostics(self) -> str:
        return self.worker.diagnostics()

    def close(self) -> None:
        self.worker.close()
        self.bundle_dir.cleanup()


def _start_deno(behaviour: Behaviour, limits: ChannelLimits) -> ContractWorker:
    bundle_dir = tempfile.TemporaryDirectory(prefix="agentflow-channel-contract-")
    source = f"export function contract_case() {{\n{_DENO_BEHAVIOURS[behaviour]}\n}}\n"
    materialize_sandbox_bundle(bundle_dir=bundle_dir.name, source=source)
    worker = SandboxWorker(
        argv=build_deno_run_argv(bundle_dir=bundle_dir.name, network_allowlist=()),
        network_allowlist=(),
        announces_ready=False,
        channel_limits=limits,
        resource_limits=TOOL_WORKER_RESOURCES,
    )
    return _DenoWorker(worker=worker, bundle_dir=bundle_dir)


SANDBOX_CHANNEL_RUNTIMES = (SandboxChannelRuntime(name="deno", available=deno_executable_ready, start=_start_deno),)
