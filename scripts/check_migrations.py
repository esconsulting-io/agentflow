"""Deprecated entry point for the migration lint (rulebook MIG-2 to MIG-5).

The checks are rules `MIG-2/naming`, `MIG-3/downgrade`, `MIG-4/online-index`, `MIG-4/timeout`, `MIG-5/imports` and
`MIG-5/hot-table` in rules/mig_migration_lint.py. Run them with `make rules`, or
`python -m scripts.af_rules --rule MIG-2 --rule MIG-3 --rule MIG-4 --rule MIG-5`; `--explain MIG-4` describes them.

    python -m scripts.check_migrations            # lint agentflow_core/migrations/versions
    python -m scripts.check_migrations PATH...    # lint specific revision files
"""

from __future__ import annotations

import sys

from rules.engine.cli import legacy_gate

RULE_IDS = (
    "MIG-2/naming",
    "MIG-3/downgrade",
    "MIG-4/online-index",
    "MIG-4/timeout",
    "MIG-5/imports",
    "MIG-5/hot-table",
)

if __name__ == "__main__":
    # The old command took revision paths positionally; the engine takes them as --paths.
    argv = sys.argv[1:]
    if argv and not argv[0].startswith("-"):
        argv = ["--paths", *argv]
    sys.exit(legacy_gate(RULE_IDS, argv, description="Migration lint above the frozen watermark (MIG-2 to MIG-5)"))
