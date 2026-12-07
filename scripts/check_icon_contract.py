"""Deprecated entry point for AF003 UI icon wire contract.

The check is rule `AF-3/icon-contract` in rules/. Run it with `make rules`, or
`python scripts/af_rules.py --rule AF-3/icon-contract`; `--explain AF-3/icon-contract` describes it.
"""

from __future__ import annotations

from pathlib import Path
import sys

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from rules.engine.cli import legacy_gate  # noqa: E402 - the repo root must be importable first

if __name__ == "__main__":
    sys.exit(legacy_gate(("AF-3/icon-contract",), description="AF003 UI icon wire contract"))
