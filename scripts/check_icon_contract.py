"""Deprecated entry point for AF003 UI icon wire contract.

The check is rule `AF-3/icon-contract` in rules/. Run it with `make rules`, or
`python -m scripts.af_rules --rule AF-3/icon-contract`; `--explain AF-3/icon-contract` describes it.
"""

from __future__ import annotations

import sys

from rules.engine.cli import legacy_gate

if __name__ == "__main__":
    sys.exit(legacy_gate(("AF-3/icon-contract",), description="AF003 UI icon wire contract"))
