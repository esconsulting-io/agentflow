"""Deprecated entry point for the migration lint (rulebook MIG-2 to MIG-5).

The checks are rules `MIG-2/naming`, `MIG-3/downgrade`, `MIG-4/online-index`, `MIG-4/timeout`, `MIG-5/imports` and
`MIG-5/hot-table` in rules/mig_migration_lint.py. Run them with `make rules`, or
`python scripts/af_rules.py --rule MIG-2 --rule MIG-3 --rule MIG-4 --rule MIG-5`; `--explain MIG-4` describes them.

    python scripts/check_migrations.py            # lint migrations/versions
    python scripts/check_migrations.py PATH...    # lint specific revision files
"""

from __future__ import annotations

from pathlib import Path
import sys

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from rules.engine.cli import legacy_gate  # noqa: E402 - the repo root must be importable first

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
