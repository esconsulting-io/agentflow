"""Check that the customer toolkit Deno sandbox can execute code.

Usage:
    uv run python scripts/check_deno_sandbox.py
"""

from __future__ import annotations

import sys

from framework.tools.sandbox.probe import probe_sandbox_runner


def main() -> int:
    result = probe_sandbox_runner()
    if result.ready:
        print(f"Deno sandbox ready (mode={result.mode}, execution_time={result.execution_time:.3f}s)")
        return 0
    print(f"Deno sandbox unavailable: {result.error or 'unknown error'}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
