"""Check that the customer toolkit WASM sandbox can execute code.

Intended for release-image validation:
    uv run python scripts/check_wasm_sandbox.py
"""

from __future__ import annotations

import sys

from framework.tools.secure_executor import probe_wasm_sandbox


def main() -> int:
    result = probe_wasm_sandbox()
    print(result.to_dict())
    return 0 if result.ready else 1


if __name__ == "__main__":
    sys.exit(main())
