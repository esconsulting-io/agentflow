"""Deprecated entry point for AF002 runtime schema ownership.

The check is rule `AF-2/runtime-ddl` in rules/. Run it with `make rules`, or
`python -m scripts.af_rules --rule AF-2/runtime-ddl`; `--explain AF-2/runtime-ddl` describes it.
"""

from __future__ import annotations

import sys

from rules.engine.cli import legacy_gate

if __name__ == "__main__":
    sys.exit(legacy_gate(("AF-2/runtime-ddl",), description="AF002 runtime schema ownership"))
