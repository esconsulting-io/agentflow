"""Deprecated entry point for AF005 protected security tests.

The check is rule `AF-5/protected-tests` in rules/. Run it with `make rules`, or
`python -m scripts.af_rules --rule AF-5/protected-tests`; `--explain AF-5/protected-tests` describes it.
"""

from __future__ import annotations

import sys

from rules.engine.cli import legacy_gate

if __name__ == "__main__":
    sys.exit(legacy_gate(("AF-5/protected-tests",), description="AF005 protected security tests"))
