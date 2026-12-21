#!/usr/bin/env python3
"""Deprecated entry point for the unconditional pytest skip policy.

The check is rule `TEST-2/unconditional-skip` in rules/test_2_unconditional_skip.py. Run it with `make rules`, or
`python -m scripts.af_rules --rule TEST-2/unconditional-skip`; `--explain TEST-2/unconditional-skip` describes it.
"""

from __future__ import annotations

import sys

from rules.engine.cli import legacy_gate

if __name__ == "__main__":
    sys.exit(legacy_gate(("TEST-2/unconditional-skip",), description="Reject unconditional pytest skip markers."))
