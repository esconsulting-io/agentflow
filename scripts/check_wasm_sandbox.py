"""Backward-compatible wrapper for the Deno sandbox readiness check."""

from __future__ import annotations

try:
    from scripts.check_deno_sandbox import main
except ModuleNotFoundError:  # direct `python scripts/check_wasm_sandbox.py`
    from check_deno_sandbox import main

if __name__ == "__main__":
    raise SystemExit(main())
