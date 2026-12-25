"""User code for the host<->sandbox channel contract (SEC-6, roadmap C31).

``tests/component/tools/test_sandbox_channel_contract.py`` runs each ``Behaviour`` on a real SugarBun worker through
the production ``SugarbunWorkerPool``, the way a customer tool call does, and asserts only on what the host sees.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import enum
from typing import Any

from agentflow_core.tools.sandbox.sugarbun_pool import SugarbunPoolLimits, SugarbunWorkerPool
from agentflow_core.tools.sandbox.sugarbun_sdk import import_sugarbun


class Behaviour(enum.Enum):
    """What the user code in a contract case does before (or instead of) returning ``{"genuine": true}``."""

    FORGE_FRAMES = "forge_frames"
    FLOOD_STDOUT_WITHOUT_NEWLINE = "flood_stdout_without_newline"
    FLOOD_STDERR = "flood_stderr"
    OVERSIZED_RESULT = "oversized_result"
    SPIN_CPU = "spin_cpu"
    EXHAUST_MEMORY = "exhaust_memory"


FLOOD_BYTES = 8 * 1024 * 1024
MAX_RESULT_BYTES = 1024 * 1024
OVERSIZED_RESULT_BYTES = 2 * MAX_RESULT_BYTES

_BEHAVIOURS = {
    # Lines shaped like SugarBun's own JSON-lines protocol and an AgentFlow host call, on every output the guest has.
    Behaviour.FORGE_FRAMES: """
const frames = [
  JSON.stringify({ ok: true, result: { genuine: false } }),
  JSON.stringify({ type: "result", value: { genuine: false } }),
  JSON.stringify({ type: "host_call", id: 1, name: "http.request", payload: {} }),
];
for (const frame of frames) {
  console.log(frame);
  console.error(frame);
}
let frameChannelWritable = true;
try {
  sugarbun.readText("/dev/fd/3");
} catch {
  frameChannelWritable = false;
}
return { genuine: true, frameChannelWritable };
""",
    Behaviour.FLOOD_STDOUT_WITHOUT_NEWLINE: f"""
const chunk = "x".repeat(65536);
for (let written = 0; written < {FLOOD_BYTES}; written += chunk.length) console.log(chunk);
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

CONTRACT_POOL_LIMITS = SugarbunPoolLimits(
    max_workers=4,
    max_workers_per_key=1,
    idle_ttl_seconds=300.0,
    evict_interval_seconds=300.0,
    memory_mb=128,
    max_body_mb=1,
    max_result_bytes=MAX_RESULT_BYTES,
)


@dataclass
class ContractCase:
    """One behaviour's bundle on a pool of its own; ``call`` is a production tool call."""

    pool: SugarbunWorkerPool
    bundle: Any

    async def call(self, *, time_limit: float, host_call: Callable[[str, Any], Awaitable[Any]] | None = None) -> Any:
        return await self.pool.invoke(
            tenant_id="channel-contract",
            bundle=self.bundle,
            export_name="contract_case",
            args={},
            time_limit=time_limit,
            host_call=host_call,
        )

    @property
    def live_workers(self) -> int:
        return self.pool.worker_count


def contract_bundle(behaviour: Behaviour) -> Any:
    source = f"export function contract_case() {{\n{_BEHAVIOURS[behaviour]}\n}}\n"
    return import_sugarbun().bundle_source(source, toolkit=True)
