"""Deprecated entry point for AF004 database test boundaries.

The check is rule `AF-4/database-test-double` in rules/. Run it with `make rules`, or
`python -m scripts.af_rules --rule AF-4/database-test-double`; `--explain AF-4/database-test-double` describes it.
"""

from __future__ import annotations

import sys

from rules.engine.cli import legacy_gate

if __name__ == "__main__":
    sys.exit(legacy_gate(("AF-4/database-test-double",), description="AF004 database test boundaries"))
