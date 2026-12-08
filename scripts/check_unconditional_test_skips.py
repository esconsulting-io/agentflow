#!/usr/bin/env python3
"""Deprecated entry point for the unconditional pytest skip policy.

The check is rule `TEST-2/unconditional-skip` in rules/test_2_unconditional_skip.py. Run it with `make rules`, or
`python scripts/af_rules.py --rule TEST-2/unconditional-skip`; `--explain TEST-2/unconditional-skip` describes it.
"""

from __future__ import annotations

from pathlib import Path
import sys

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from rules.engine.cli import legacy_gate  # noqa: E402 - the repo root must be importable first

if __name__ == "__main__":
    sys.exit(legacy_gate(("TEST-2/unconditional-skip",), description="Reject unconditional pytest skip markers."))
