"""Check that the SugarBun sandbox can run a customer toolkit and a Python analysis.

Usage:
    uv run python scripts/check_sandbox.py
"""

from __future__ import annotations

import sys
import time

from agentflow_core.tools.sandbox.probe import probe_sandbox_runner
from agentflow_core.tools.sandbox.worker_pool import SandboxWorkerPool

_PYTHON_PROBE = "import pandas as pd\nresult = int(pd.Series([1, 2, 3]).sum())"
_PYTHON_PROBE_TIMEOUT_SECONDS = 60.0


def _check_python_analysis() -> float:
    """Run pandas on a Pyodide worker and return how long loading and running it took."""
    pool = SandboxWorkerPool()
    start = time.monotonic()
    try:
        outcome = pool.run_python(
            tenant_id="sandbox-check",
            params={"code": _PYTHON_PROBE, "table_csv": None, "max_output_chars": 1000},
            timeout=_PYTHON_PROBE_TIMEOUT_SECONDS,
            startup_timeout=_PYTHON_PROBE_TIMEOUT_SECONDS,
        )
    finally:
        pool.shutdown()
    if outcome.get("status") != "success" or outcome.get("result") != 6:
        raise RuntimeError(f"Unexpected Python probe result: {outcome!r}")
    return time.monotonic() - start


def main() -> int:
    result = probe_sandbox_runner()
    if not result.ready:
        print(f"SugarBun sandbox unavailable: {result.error or 'unknown error'}", file=sys.stderr)
        return 1
    print(f"SugarBun sandbox ready (memory_limit={result.memory_limit}, execution_time={result.execution_time:.3f}s)")
    try:
        elapsed = _check_python_analysis()
    except Exception as exc:  # noqa: BLE001 - a failed check reports any cause and exits non-zero
        print(f"Python analysis sandbox unavailable: {exc}", file=sys.stderr)
        return 1
    print(f"Python analysis sandbox ready (execution_time={elapsed:.3f}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
